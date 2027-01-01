"""The search that puts the best results first, and says why each one is there.

What is written is a description, except for its filters (see db.split_query). Every image gets a score. The page shows
the ones that are surely meant, after them the ones that are near, and last whatever else has all the words:
nothing that the search for exact words finds is missing.

The numbers here were chosen by measuring, see docs/search-and-tagging-design.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import re
import sqlite3
import threading
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from . import db, meaning, words
from .models import SEARCH, Models

MOST = 60        # near results; more of them only hide the good ones
KEEP = 8         # searches whose results are kept, for the next page of a list and for another kind
STATES = 2       # and of how many states of the images: the vectors of each may take 60 MB
WRITING = 300    # ms; so long a search waits for the right to put new texts in the table of the words
SNIPPET = 80     # characters of a text around the word that was found
MEANING = 160    # and of the piece whose meaning is near
LIFT = 0.3       # how far a page goes towards the best page of the same document
SHARE = 0.15     # what one standard deviation counts beside the words, which are between 0 and 1


class Limits(NamedTuple):
    sure: float
    near: float


BY_WORDS = Limits(0.5, 0.03)  # when there is only the score of the words


def by_meaning(images: int) -> Limits:
    """The more images there are, the higher is the best score that something gets by chance."""
    return Limits(1.0 + 0.1 * math.log2(max(1.0, images / 1600)), 0.4)


class Images:
    """What is known about the images, in memory. Each part is read again only when its mark in the table `changed`
    is another one, so nothing here is old, whoever wrote in the database."""

    def __init__(self):
        self.marks: dict[str, int] = {}
        self.paths: dict[int, str] = {}      # of the images that are not missing, in small letters
        self.place: dict[int, int] = {}      # the newest image is 0
        self.kinds: dict[int, str] = {}
        self.times: dict[int, int] = {}      # when it was taken, in seconds
        self.tags: dict[str, set[int]] = {}
        self.texts: dict[int, str] = {}      # in small letters, with single spaces
        self.words: words.Words | None = None
        self.space: meaning.Space | None = None  # only when it was asked for

    def refreshed(self, conn: sqlite3.Connection) -> Images:
        """The same when nothing has changed, or a new one: a search that is going on keeps the old one."""
        marks = _marks(conn)
        other = {what for what, mark in marks.items() if mark != self.marks.get(what)}
        if other & {"texts", "images"}:
            filled = _fill(conn)
            marks = _marks(conn)
            if not filled:
                marks.pop("texts")  # it is tried again at the next search
            other = {what for what, mark in marks.items() if mark != self.marks.get(what)} | ({"texts"} if not filled else set())
        if not other:
            return self
        new = Images()
        new.__dict__.update(self.__dict__, marks=marks)  # the mark is read before the data, so a change in between is seen the next time
        if "images" in other:
            new._read_images(conn)
        if other & {"images", "tags"}:
            new.tags = defaultdict(set)
            for i, name in conn.execute("SELECT it.image_id, t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id"):
                if i in new.paths:
                    new.tags[name].add(i)
            new.tag_words = words.Names(1.5, ((i, name) for name, ids in new.tags.items() for i in ids))
        if other & {"images", "texts"}:
            new.texts = {i: text for i, text in conn.execute("SELECT image_id, norm FROM ocr WHERE norm != ''") if i in new.paths}
        if other & {"images", "tags", "texts"}:
            new.words = words.Words(conn, len(new.paths), new.tag_words, new.path_words, new.texts)
        if other & {"images", "texts", "looks"}:
            new.space = None
        return new

    def _read_images(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT i.id, i.path, i.kind, CAST(COALESCE(strftime('%s', i.taken), i.mtime, 0) AS INTEGER) FROM images i "
                            f"WHERE i.missing = 0 ORDER BY {db._NEWEST}").fetchall()
        self.paths = {r[0]: r[1].lower() for r in rows}
        self.place = {r[0]: n for n, r in enumerate(rows)}
        self.kinds = {r[0]: r[2] for r in rows}
        self.times = {r[0]: r[3] for r in rows}
        self.path_words = words.Names(1.0, ((r[0], words.of_path(r[1])) for r in rows))

    def having(self, description: str) -> tuple[set[int], set[int]]:
        """What the search for exact words finds, without the words that say nothing: the images that have every word in a
        tag or in the path, and the ones that have every word anywhere. A short number inside a longer one, or among letters, as in the
        names of most photos, is only for the second."""
        terms = [term for _, word in db.parse_query(description)[0] if (term := word.strip(".,:;?!()"))]
        terms = [term for term in terms if term not in words.STOP] or terms
        named, anywhere = (set(self.paths), set(self.paths)) if terms else (set(), set())
        for term in sorted(terms, key=len, reverse=True):  # a long word is seldom, so the next ones look at few images
            has = re.compile(db.term_pattern(term)).search
            part = db.sure_part(term)
            tagged = set().union(*(ids for name, ids in self.tags.items() if has(name)))
            here = anywhere & tagged | {i for i in anywhere if part in self.paths[i] and has(self.paths[i])}
            named &= here
            if term.isdigit() and len(term) < 4:
                alone = re.compile(rf"(?<![^\W_]){term}(?![^\W_])").search
                named &= set().union(*(ids for name, ids in self.tags.items() if alone(name))) | {i for i in named if alone(self.paths[i])}
            anywhere = here | {i for i in anywhere - here if part in self.texts.get(i, "") and has(self.texts[i])}
        return named, anywhere


def _fill(conn: sqlite3.Connection) -> bool:
    """New texts go in the table of the words. When that is not possible now (the disk is full, or somebody else is writing),
    the search goes on without them: False."""
    wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute(f"PRAGMA busy_timeout = {WRITING}")
        words.fill(conn)
        return True
    except sqlite3.OperationalError:
        logging.getLogger(__name__).warning("the words of the new texts", exc_info=True)
        return False
    finally:
        conn.execute(f"PRAGMA busy_timeout = {wait}")


def _marks(conn: sqlite3.Connection) -> dict[str, int]:
    return dict(conn.execute("SELECT what, mark FROM changed").fetchall())


@dataclass
class Ranked:
    """All images in the order of one search, before the filters."""
    images: Images
    limits: Limits
    scores: dict[int, float]
    own: dict[int, float]       # the score without what comes from words taken for a mistake, and from other images
    beside: set[int]            # shown only because of a page or a photo of the same thing
    share: dict[int, float]     # of the searched words
    hits: list[words.Hit]
    named: set[int]             # have every word in a tag or in the path
    anywhere: set[int]          # have every word somewhere
    near: meaning.Near | None   # None when only the words were looked for
    name: str = ""              # another one when anything in it may be other; the next pages of a list are asked with it

    def show(self, allowed: set[int]) -> tuple[list[int], int]:
        """What the page shows of the allowed images, and how many of the first ones are sure. A word that nothing has may be
        close to another one by chance, and the best result may be a wrong one, so what these give counts for the order and
        makes nothing sure."""
        score, place, known, least = lambda i: self.scores.get(i, 0.0), self.images.place, self.scores.get, self.limits.near
        maybe = [i for i in allowed if known(i, 0.0) >= least or i in self.anywhere]
        maybe.sort(key=lambda i: (-score(i), place.get(i, 0)))
        sure = [i for i in maybe if self.own.get(i, 0.0) >= self.limits.sure]
        first = set(sure)
        sure += [i for i in maybe if i in self.named and i not in first]
        first = set(sure)
        rest = [i for i in maybe if i not in first]
        near = [i for i in rest if score(i) >= self.limits.near][:MOST]
        first = set(near)
        return sure + near + [i for i in rest if i in self.anywhere and i not in first], len(sure)


class Ranker:
    """Answers the searches of one gallery, from any number of threads."""

    def __init__(self, models: Models | None = None):
        self.models = models
        self._images = Images()
        self._lock = threading.Lock()  # held while something is read again
        self._kept: OrderedDict[str, Ranked] = OrderedDict()  # by their names
        self._vectors: OrderedDict[str, tuple[np.ndarray, np.ndarray]] = OrderedDict()  # of the last searches; they do not depend on the images
        self._turn = threading.Lock()  # held while the models work: for one search at a time
        self._last = 0                 # number of the newest search that waits for them
        self._beside = ThreadPoolExecutor(1, "search")
        self._usual: threading.Thread | None = None

    def images(self, conn: sqlite3.Connection) -> Images:
        with self._lock:
            self._images = self._images.refreshed(conn)
            return self._images

    def rank(self, conn: sqlite3.Connection, description: str, again: bool = False, name: str = "") -> tuple[Ranked, str]:
        """The order, and why only the words were looked for: "off", "model" (not there or broken), "failed" or "loading"
        (ask again); "" when the meaning was looked for too.
        again: the page brings its photos up to date, nobody is searching.
        name: of the order that the page has the beginning of. It gets the same one, also when the images have changed since,
        or when it was only by words, as long as it is kept."""
        with self._lock:
            if name in self._kept:
                self._kept.move_to_end(name)
                if not again:
                    return self._kept[name], ""
        images = self.images(conn)
        vectors, without = self._ask(conn, description, again)
        key = hashlib.sha256(repr((description, vectors is not None, *sorted(images.marks.items()))).encode()).hexdigest()[:16]
        with self._lock:
            if (kept := self._kept.get(key)) is not None:
                self._kept.move_to_end(key)
                return kept, without
        near = None
        if vectors is not None:
            with self._lock:
                if images.space is None:
                    images.space = meaning.Space(conn, images.kinds, images.times, self.models.look, meaning.usual(conn))
            near = images.space.near(*vectors)
        ranked = self._rank(conn, images, description, near)
        ranked.name = key
        with self._lock:
            _keep(self._kept, key, ranked)
            states = list({id(r.images): None for r in reversed(self._kept.values())})[:STATES]
            for old in [k for k, r in self._kept.items() if id(r.images) not in states]:
                del self._kept[old]
        return ranked, without

    def _rank(self, conn: sqlite3.Connection, images: Images, description: str, near: meaning.Near | None) -> Ranked:
        hits = images.words.hits(conn, description)
        said, share = images.words.scores(hits)
        plain = images.words.scores(hits, corrected=False)[0] if any(h.others for h in hits) else said
        having = images.having(description)
        if near is None:
            return Ranked(images, BY_WORDS, said, plain, set(), share, hits, *having, None)
        limits, ids = by_meaning(len(images.paths)), near.space.ids.tolist()
        by_said, by_plain = (near.space.numbers(by) for by in (said, plain))
        scores = by_said + SHARE * near.far
        own = by_plain + SHARE * near.far
        if ids:
            scores = by_said + SHARE * near.and_like(int(scores.argmax())).far
        alone = scores
        scores = np.maximum(alone, alone + LIFT * (near.space.best_mate(alone) - alone))
        beside = {ids[n] for n in np.flatnonzero((alone < limits.near) & (scores >= limits.near)).tolist()}
        return Ranked(images, limits, dict(zip(ids, scores.tolist())), dict(zip(ids, own.tolist())), beside, share, hits, *having, near)

    # ------------------------------------------------ the models

    def _ask(self, conn: sqlite3.Connection, description: str, again: bool) -> tuple[tuple[np.ndarray, np.ndarray] | None, str]:
        """The vectors of a search: for the texts and for the looks."""
        with self._lock:
            known = self._vectors.get(description)
            if known is not None:
                self._vectors.move_to_end(description)
        without = self.without(conn, prepare=known is None)
        if without in ("off", "model"):
            return None, without
        if known is not None:
            return known, ""
        if not again:
            self.models.searching()
            with self._lock:
                self._last += 1
        mine = self._last
        if without:
            return None, without
        with self._turn:
            if mine != self._last:
                return None, "loading"  # the page has asked for something newer meanwhile and does not wait for this
            try:
                vectors = self._make(description)
            except Exception:
                logging.getLogger(__name__).exception("search by meaning")
                return None, "model" if self.models.broken(*SEARCH) else "failed"
        with self._lock:
            _keep(self._vectors, description, vectors)
        return vectors, ""

    def without(self, conn: sqlite3.Connection, prepare: bool = True) -> str:
        """Why a search by meaning cannot be answered now, in the words of rank(); "" when it can.
        prepare: what is missing in the memory is loaded in the background."""
        if db.get_settings(conn)["meaning_enabled"] != "1":
            return "off"
        if self.models is None or not self.models.searches or self.models.broken(*SEARCH):
            return "model"
        if not self.models.loaded(*SEARCH):
            if prepare:
                self.models.prepare()
            return "loading"
        if meaning.usual(conn) is None:
            with self._lock:
                if self._usual is None or not self._usual.is_alive():
                    path = conn.execute("PRAGMA database_list").fetchone()[2]
                    self._usual = threading.Thread(target=self._make_usual, args=(path,), name="usual searches", daemon=True)
                    self._usual.start()
            return "loading"
        return ""

    def _make_usual(self, path: str) -> None:
        with contextlib.closing(db.connect(path)) as conn, self.models.use("text") as model:
            meaning.usual(conn, model)

    def _make(self, description: str) -> tuple[np.ndarray, np.ndarray]:
        def look() -> np.ndarray:
            with self.models.use("english") as english, self.models.use("look") as model:
                return model.embed_texts([meaning.look_words(description, english)])[0]

        beside = self._beside.submit(look)
        try:
            with self.models.use("text") as model:
                text = model.vector(description)
        finally:
            looked = beside.result()
        return text, looked


def _keep(kept: OrderedDict, key, value) -> None:
    kept[key] = value
    while len(kept) > KEEP:
        kept.popitem(last=False)


# ---------------------------------------------------------------- why something is found

class Marker:
    """Finds the searched words in a text, also when they are written in another way there."""

    def __init__(self, hits: list[words.Hit]):
        self.stems: dict[str, int] = {}          # what stands for a word, and the number of the hit
        self.begins: list[tuple[str, int]] = []
        self.numbers: list[tuple[str, int]] = []
        self.dates: list[tuple[str, int]] = []
        for n, h in enumerate(hits):
            find = h.term.find
            if find.startswith("has:"):
                number = find[4:]
                self.numbers.append((number, n))
                if m := re.fullmatch(r"[^\W\d_]{1,4}(\d{5,})", number):
                    self.numbers.append((m[1], n))
                self.stems["n" + number] = n
            elif re.fullmatch(r"date\d+", find):
                self.dates.append((find, n))
            else:
                for stem in h.others or find.split():
                    self.stems[stem] = n
                    if not h.others and stem.isalpha() and len(stem) >= 4:
                        self.begins.append((stem, n))

    def _word(self, word: str) -> int | None:
        found = words.terms(word)
        for stem in found:
            if stem in self.stems:
                return self.stems[stem]
        return next((n for stem in found for start, n in self.begins if stem.startswith(start)), None)

    def places(self, text: str) -> list[tuple[int, int, int]]:
        """(from, to, number of the hit), in the order of the text."""
        small = text.lower() if len(text.lower()) == len(text) else "".join(low if len(low := c.lower()) == 1 else c for c in text)
        small, out = small.replace("ѝ", "й"), []
        for m in words.WORD.finditer(small):
            if (n := self._word(m[0])) is not None:
                out.append((*m.span(), n))
        for number, n in self.numbers:
            out += [(*m.span(), n) for m in re.finditer(re.escape(number), small)]
        if self.dates:
            for y, month, day, (a, b) in words.dates(small):
                out += [(a, b, n) for find, n in self.dates if f"date{y}{month:02}{day:02}".startswith(find)]
        if any(re.match(r"n\d", stem) for stem in self.stems):
            out += [(a, b, self.stems[f"n{whole}"]) for whole, (a, b) in words.amounts(small) if f"n{whole}" in self.stems]
        return sorted(set(out))


def snippet(text: str, places: list[tuple[int, int, int]], best: int) -> tuple[int, int]:
    """The part of the text to show: around the word that matters most, where most of the other ones are near it."""
    a, b = max(((a, b) for a, b, n in places if n == best),
               key=lambda at: (len({n for x, y, n in places if x >= at[0] and y <= at[0] + SNIPPET * 3 // 4}), -at[0]))
    line = text.rfind("\n", 0, a) + 1
    start = max(line, a - SNIPPET // 4)
    if start > line:  # from the beginning of a word
        start = min(a, start + len(re.match(r"\S*\s*", text[start:a])[0]))
    stop = max(b, start + SNIPPET)
    if stop < len(text):
        stop = max(b, text.rfind(" ", b, stop + 1), text.rfind("\n", b, stop + 1))
    return start, min(stop, len(text))


def _shown(text: str, start: int, stop: int, places: list[tuple[int, int, int]]) -> tuple[str, list[list[int]]]:
    """This part of the text in one line, and which characters of it are the searched words."""
    marks: list[list[int]] = []
    for a, b, _ in places:
        if start <= a and b <= stop:
            if marks and a - start <= marks[-1][1]:
                marks[-1][1] = max(marks[-1][1], b - start)
            else:
                marks.append([a - start, b - start])
    return re.sub(r"\s", " ", text[start:stop]).rstrip(), marks


def reasons(conn: sqlite3.Connection, ranked: Ranked, items: list[dict]) -> dict[int, dict]:
    """image -> {"how", "text", "marks", "at"} for the photos on the page, as db.search gives them."""
    marker = Marker(ranked.hits)
    texts = dict(conn.execute(f"SELECT image_id, text FROM ocr WHERE image_id IN ({','.join('?' * len(items))})", [it["id"] for it in items]).fetchall())
    out = {}
    for it in items:
        i, text = it["id"], texts.get(it["id"], "")
        if i in ranked.beside and i not in ranked.anywhere:
            out[i] = {"how": "beside", "text": "", "marks": []}
            continue
        near = ranked.near.why(i) if ranked.near is not None and ranked.share.get(i, 0.0) < 0.5 else None
        if why := _by_meaning(near, text) if near else _by_word(ranked, marker, it, text):
            out[i] = why
    return out


def _by_meaning(near: tuple[int, int] | str, text: str) -> dict:
    if near == "look":
        return {"how": "look", "text": "", "marks": []}
    start, stop = near
    piece = " ".join(text[start:stop].split())
    if len(piece) > MEANING:
        piece = piece[:piece.rfind(" ", 0, MEANING) + 1 or MEANING].rstrip()
    return {"how": "meaning", "text": piece, "marks": [], "at": [start, stop]}


def _by_word(ranked: Ranked, marker: Marker, item: dict, text: str) -> dict | None:
    """Where the word is that gives this image the most: in its text, in a tag or in the path."""
    given = sorted((h.found[item["id"]], -n) for n, h in enumerate(ranked.hits) if item["id"] in h.found)[::-1]
    names = [("tag", tag) for tag in item["tags"]] + _path_names(item["path"])
    in_text, in_names = marker.places(text) if given else [], [(how, name, marker.places(name)) for how, name in names]
    for best in [-n for _, n in given]:
        if any(n == best for *_, n in in_text):
            start, stop = snippet(text, in_text, best)
            shown, marks = _shown(text, start, stop, in_text)
            return {"how": "text", "text": shown, "marks": marks, "at": [start, stop]}
        for how, name, places in in_names:
            if any(n == best for *_, n in places):
                return {"how": how, "text": name, "marks": _shown(name, 0, len(name), places)[1]}
    return _by_exact_word(ranked, item, text, names)


def _by_exact_word(ranked: Ranked, item: dict, text: str, names: list[tuple[str, str]]) -> dict | None:
    """For what only the search for exact words finds: it also looks inside the words and at the signs."""
    if item["id"] not in ranked.anywhere:
        return None
    for term in (h.term.said for h in ranked.hits):
        has = re.compile(db.term_pattern(term), re.I)
        for how, name in names:
            if m := has.search(name):
                return {"how": how, "text": name, "marks": [[*m.span()]]}
        if m := has.search(text):
            start, stop = snippet(text, place := [(*m.span(), 0)], 0)
            return {"how": "text", "text": _shown(text, start, stop, place)[0], "marks": [[m.start() - start, m.end() - start]], "at": [start, stop]}
    return None


def _path_names(path: str) -> list[tuple[str, str]]:
    folders, name = os.path.split(path)
    return [("name", os.path.splitext(name)[0]), *(("folder", part) for part in reversed(folders.split(os.sep)[-3:]) if part)]


def corrected(conn: sqlite3.Connection, ranked: Ranked, shown: list[int]) -> list[list[str]]:
    """Words of the search that nothing has, each with the one it was taken for, as the first result has it."""
    out = []
    for n, h in enumerate(ranked.hits):
        first = next((i for i in shown if i in h.found), None) if h.others else None
        if first is None:
            continue
        path = conn.execute("SELECT path FROM images WHERE id = ?", (first,)).fetchone()[0]
        tags = [r[0] for r in conn.execute("SELECT t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.image_id = ?", (first,))]
        for name in (ranked.images.texts.get(first, ""), *tags, *(name for _, name in _path_names(path))):
            if place := next(iter(Marker([h]).places(name)), None):
                out.append([h.term.said, name[place[0]:place[1]].lower()])
                break
    return out
