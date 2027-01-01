"""Tags for documents, screens and cards: all that speaks for a tag becomes one number, the chance that it is right.

Which tags: the names that you or a model have put on such an image, and the usual types of documents (vocabulary.py).
For every image and every name a few numbers are computed (SIGNALS); a logistic regression with constant weights
makes a chance of them. The weights were learned with scripts/search_eval.py weights from documents whose right tags are known;
docs/tagging-report.md says how good the chance is. Nothing here asks a language model or leaves the computer.

Photos are not looked at here: they have the ways in autotag.py.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import numpy as np

from . import db, meaning, ocr, words
from .lang import tr
from .models import SEARCH, Models
from .vocabulary import DOCUMENT_TYPES, DOCUMENT_WORDS

VERSION = "signals-2"   # kept in the settings (suggested_by): says that the chances in the database are these
SIGNALS = ("neighbours", "learned", "examples", "text", "look", "words", "title", "known", "words and learned")
WEIGHTS = np.array([4.132, 0.911, -0.328, 0.508, 0.495, 0.950, 0.956, -0.384, -0.676])
ALWAYS = -1.272
OWN = {"документ"}      # says only what the kind of the image says too

MINUTES = 3             # images taken so close to each other are often about the same thing
RIDGE, FOR_ALL = 0.3, 0.5   # FOR_ALL: how freely a tag may be thought to be on all documents, whatever they are like
TITLE_LINES, TITLE_WORDS = 14, 8    # a title is a short line near the top
PAGE_GAP, PAGE_SAME, PAGE_SHARE = 180, 0.75, 0.4    # pages of one document: seconds between them, how alike the texts are, what they count
SHOT, SHOT_TAGS, SHOT_CHANCE = re.compile(r"screen.?shot", re.I), {"скрийншот", "screenshot", "екранна снимка"}, 0.97

Phrase = list[set[str]]


class Suggestion(NamedTuple):
    chance: float
    note: str


# ---------------------------------------------------------------- the parts

def _stems(text: str) -> Phrase:
    """For every word the stems it may have."""
    return [set(words._stem(w)) for w in words.words(text)]


def learned(near: np.ndarray, known: np.ndarray, has: np.ndarray, ridge: float = RIDGE) -> np.ndarray:
    """Least squares with one solution for all tags: what the examples say about every image. One example of a tag is enough for
    the images that are like it. About the others a few examples say little, also when all of them have the same tag.

    near: how near every image is to every other one. known: the examples among them, as numbers of rows. has: example x tag.
    What is said about an example is what the others say about it, as if it had no tag itself."""
    if len(known) < 2:
        return np.zeros((len(near), has.shape[1]))
    middle = near.mean(0)
    k = near[:, known] - middle[known] - middle[:, None] + near.mean() + FOR_ALL
    inner = np.linalg.inv(k[known] + ridge * np.eye(len(known)))
    weights = inner @ has
    out = k @ weights
    out[known] = has - weights / inner.diagonal()[:, None]
    return out


def _odds(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 0, 1)
    return np.log((p + 0.01) / (1.01 - p))


def _standing(near: np.ndarray, there: np.ndarray) -> np.ndarray:
    """How far a name stands above its own middle over all documents, and then above the other names of the same document."""
    out = np.zeros_like(near)
    if there.any():
        rows = near[there]
        rows = (rows - rows.mean(0)) / (rows.std(0) + 1e-6)
        out[there] = (rows - rows.mean(1, keepdims=True)) / (rows.std(1, keepdims=True) + 1e-6)
    return out


def _word_nearness(texts: list[list[str]]) -> np.ndarray:
    """How many rare words two texts have in common (TF-IDF, cosine). Words of one text only do not count."""
    where = defaultdict(dict)
    for i, text in enumerate(texts):
        for t in text:
            where[t][i] = where[t].get(i, 0) + 1
    shared = [(math.log(len(texts) / len(at)), at) for at in where.values() if 1 < len(at) < len(texts)]
    out = np.zeros((len(texts), len(texts)), np.float32)
    for start in range(0, len(shared), 2000):  # some words at a time: all of them together would take gigabytes
        part = shared[start:start + 2000]
        x = np.zeros((len(texts), len(part)), np.float32)
        for col, (rare, at) in enumerate(part):
            for i, n in at.items():
                x[i, col] = (1 + math.log(n)) * rare
        out += x @ x.T
    size = np.sqrt(np.maximum(out.diagonal(), 1e-12))
    return out / size[:, None] / size[None]


# ---------------------------------------------------------------- which tags, and their vectors

def _key(name: str) -> tuple[str, ...]:
    return tuple(min(s) for s in _stems(name))


def names(conn: sqlite3.Connection, on: dict[int, set[str]]) -> dict[str, list[tuple[str, Phrase]]]:
    """Every tag that may be suggested, with the words that speak for it. on: the tags of the documents.
    A type of a document that is used under another form or name (`договори`, or renamed) is not a second tag."""
    alias = dict(conn.execute("SELECT name, tag FROM tag_alias").fetchall())
    used = {t for tags in on.values() for t in tags} - OWN
    given = {_key(t): said for t, said in DOCUMENT_WORDS.items()} | {_key(alias[t]): said for t, said in DOCUMENT_WORDS.items() if alias.get(t)}
    have = set(map(_key, used))
    used |= {t for t in DOCUMENT_TYPES if t not in alias and _key(t) not in have}
    phrases = lambda t: [t, *filter(None, map(str.strip, given.get(_key(t), "").split(";")))]
    return {t: [(p, _stems(p)) for p in phrases(t)] for t in sorted(used)}


def _with_words(name: str) -> bool:
    return _key(name) in {_key(t) for t in DOCUMENT_WORDS}


def name_vectors(conn: sqlite3.Connection, tags: list[str], models: Models | None, look: str) -> tuple[np.ndarray, np.ndarray] | None:
    """The vectors of the names for the texts and for the looks. They are kept, so a known name loads no model.
    None when a new name cannot be compared, because the models are not here."""
    def borrowed(key: str, make: Callable) -> Callable:
        def out(missing: list[str]) -> np.ndarray:
            if models is None or not models.searches or models.broken(*SEARCH):
                raise LookupError
            with models.use(key) as model:
                return make(model, missing)
        return out

    def looks(model, missing: list[str]) -> np.ndarray:
        with models.use("english") as translator:  # the model of the images knows English best
            asked = [text for t in missing for text in (t, f"a photo of {meaning.look_words(t, translator)}")]
        rows = np.asarray(model.embed_texts(asked), np.float32).reshape(len(missing), 2, -1).mean(1)
        return rows / np.maximum(np.linalg.norm(rows, axis=1, keepdims=True), 1e-12)

    try:
        return (meaning.phrases(conn, tags, meaning.MODEL, borrowed("text", lambda model, missing: np.stack([model.vector(t) for t in missing]))),
                meaning.phrases(conn, tags, f"{look} tag", borrowed("look", looks)))
    except LookupError:
        return None


# ---------------------------------------------------------------- the numbers

class Numbers:
    """For every image that is no photo and every tag the SIGNALS. An image that has tags already is looked at as if it had none.

    ids, names: the rows and the columns. values: image x tag x signal. asked: False where a tag is known only from this very image."""

    def __init__(self, conn: sqlite3.Connection, models: Models | None, look: str):
        self.ready = False
        images = {r[0]: r for r in conn.execute("SELECT id, kind, path, CAST(COALESCE(strftime('%s', taken), mtime, 0) AS INTEGER) FROM images WHERE missing = 0")}
        self.ids = ids = [i for i, r in images.items() if r[1] != "photo"]
        self.tagged = self._examples(conn, images)
        self.words = names(conn, {i: tags for i, tags in self.tagged.items() if images[i][1] != "photo"})
        self.names = list(self.words)
        if not ids or not self.names or (vectors := name_vectors(conn, self.names, models, look)) is None:
            return
        self.ready = True
        at, col = {i: n for n, i in enumerate(ids)}, {t: n for n, t in enumerate(self.names)}
        self.paths, self.kinds, self.when = [images[i][2] for i in ids], np.array([images[i][1] for i in ids]), np.array([images[i][3] for i in ids])
        texts = {i: t for i, t in conn.execute("SELECT image_id, text FROM ocr WHERE text != ''") if i in at}

        pieces = defaultdict(list)
        for i, vec in conn.execute("SELECT v.image_id, v.vec FROM text_vectors v JOIN text_index x ON x.image_id = v.image_id AND x.vectors = ?", (meaning.MODEL,)):
            if i in at or i in self.tagged:
                pieces[i].append(np.frombuffer(vec, np.float32))
        middle = {i: meaning._unit(np.mean(p, 0)) for i, p in pieces.items()}
        near = np.zeros((len(ids), len(col)))
        for i, p in pieces.items():
            if i in at:
                near[at[i]] = (np.stack(p) @ vectors[0].T).max(0)
        text = _standing(near, np.array([i in pieces for i in ids]))

        near, there = np.zeros((len(ids), len(col))), np.zeros(len(ids), bool)
        for i, vec in conn.execute("SELECT image_id, vec FROM embeddings WHERE model = ? AND length(vec) > 0", (look,)):
            if i in at:
                near[at[i]], there[at[i]] = vectors[1] @ np.frombuffer(vec, np.float16).astype(np.float32), True
        seen = _standing(near, there)

        self.found, title = self._said(texts)
        spoken = np.log1p(np.array([[len(self.found.get((n, k), ())) for k in range(len(col))] for n in range(len(ids))], float))
        like = (_odds(self._by_vectors(middle)) + _odds(self._by_words(texts))) / 2
        count = np.array([sum(t in tags for tags in self.tagged.values()) for t in self.names])
        own = self._own()
        self.asked = (count[None] - own > 0) | np.array([t in DOCUMENT_TYPES for t in self.names])[None]
        known = np.broadcast_to(np.array([float(_with_words(t)) for t in self.names]), own.shape)
        self.values = np.stack([self._beside(own), like, np.log1p(count[None] - own), text, seen, spoken, title, known, spoken * like], axis=2)
        self.pages = self._pages(middle)

    @staticmethod
    def _examples(conn: sqlite3.Connection, images: dict) -> dict[int, set[str]]:
        """Which image has which tag: the ones you have set or confirmed, and the ones that a model chose after reading the document,
        if you have not taken them away."""
        out = defaultdict(set)
        for i, t in conn.execute("SELECT it.image_id, t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source = 'manual'"):
            out[i].add(t)
        away = {(i, t) for i, t in conn.execute("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id")}
        for pair in ocr.file_tags(conn):
            if pair not in away:
                out[pair[0]].add(pair[1])
        return {i: tags for i, tags in out.items() if i in images}

    def _own(self) -> np.ndarray:
        return np.array([[float(t in self.tagged.get(i, ())) for t in self.names] for i in self.ids])

    def _said(self, texts: dict[int, str]) -> tuple[dict[tuple[int, int], list[str]], np.ndarray]:
        """Which of its words an image has for a tag, and whether one of them is in a title."""
        found, title = {}, np.zeros((len(self.ids), len(self.names)))
        begins = defaultdict(list)  # the phrases that can begin with a stem, so that a text is walked through once
        for k, phrases in enumerate(self.words.values()):
            for said, phrase in phrases:
                for stem in phrase[0] if phrase else ():
                    begins[stem].append((k, said, phrase))

        def spoken(row: Phrase) -> dict[int, list[str]]:
            out = defaultdict(list)
            for m, stems in enumerate(row):
                for k, said, phrase in (x for stem in stems for x in begins.get(stem, ())):
                    if said not in out[k] and m + len(phrase) <= len(row) and all(row[m + d] & part for d, part in enumerate(phrase)):
                        out[k].append(said)
            return out

        for n, i in enumerate(self.ids):
            text = texts.get(i, "")
            found.update({(n, k): said for k, said in spoken(_stems(text)).items() if said})
            for line in [line for line in text.splitlines() if re.search(r"\w{2}|\w \w \w", line)][:TITLE_LINES]:
                for form in {line, re.sub(r"(?<=\b\w) (?=\w\b)", "", line)}:  # also Д О Г О В О Р
                    if len(head := _stems(form)) <= TITLE_WORDS:
                        title[n, [k for k, said in spoken(head).items() if said]] = 1
        return found, title

    def _by_vectors(self, middle: dict[int, np.ndarray]) -> np.ndarray:
        """What the meaning of the texts says. The photos with a text are examples too."""
        out, known = np.zeros((len(self.ids), len(self.names))), sorted(i for i in self.tagged if i in middle)
        rows = [i for i in self.ids if i in middle] + [i for i in known if i not in set(self.ids)]
        if rows and known:
            x, place = np.stack([middle[i] for i in rows]).astype(np.float64), {i: n for n, i in enumerate(rows)}
            has = np.array([[float(t in self.tagged[i]) for t in self.names] for i in known])
            said = learned(x @ x.T, np.array([place[i] for i in known]), has)
            for n, i in enumerate(self.ids):
                if i in place:
                    out[n] = said[place[i]]
        return out

    def _by_words(self, texts: dict[int, str]) -> np.ndarray:
        """What the words of the texts say."""
        out, rows = np.zeros((len(self.ids), len(self.names))), [n for n, i in enumerate(self.ids) if i in texts]
        known = [k for k, n in enumerate(rows) if self.ids[n] in self.tagged]
        if known:
            stems = [[words._stem(w)[0] for w in words.words(texts[self.ids[n]]) if w.isalpha() and len(w) > 2] for n in rows]
            has = np.array([[float(t in self.tagged[self.ids[rows[k]]]) for t in self.names] for k in known])
            out[rows] = learned(_word_nearness(stems).astype(np.float64), np.array(known), has)
        return out

    def _beside(self, own: np.ndarray) -> np.ndarray:
        """On which part of the images of the same kind from the same minutes the tag is, and of one more that has none:
        one image beside says less than five."""
        out, tagged = np.zeros_like(own), np.array([i in self.tagged for i in self.ids])
        order = np.argsort(self.when, kind="stable")
        times = self.when[order]
        for n, now in enumerate(self.when):
            close = order[np.searchsorted(times, now - 60 * MINUTES):np.searchsorted(times, now + 60 * MINUTES, side="right")]
            close = close[tagged[close] & (self.kinds[close] == self.kinds[n]) & (close != n)]
            out[n] = own[close].sum(0) / (len(close) + 1)
        return out

    def _pages(self, middle: dict[int, np.ndarray]) -> list[list[int]]:
        """The pages of one document: photographed one after the other, with texts that are alike."""
        groups, last = [], None
        for n in np.argsort(self.when, kind="stable").tolist():
            vec = middle.get(self.ids[n])
            if last is not None and vec is not None and self.when[n] - last[0] <= PAGE_GAP and float(vec @ last[1]) >= PAGE_SAME:
                groups[-1].append(n)
            else:
                groups.append([n])
            last = (self.when[n], vec) if vec is not None else None
        return [g for g in groups if len(g) > 1]

    # ------------------------------------------------ the chance

    def chances(self, weights: np.ndarray = WEIGHTS, always: float = ALWAYS) -> np.ndarray:
        """Image x tag. Pages of one document help each other, because the title is only on the first one."""
        score = self.values @ weights + always
        alone = score.copy()
        for group in self.pages:
            rows = alone[group]
            others = (rows.sum(0) - rows) / (len(group) - 1)
            score[group] = rows + PAGE_SHARE * (others - rows)
        self.alone = 1 / (1 + np.exp(-alone))
        out = np.where(self.asked, 1 / (1 + np.exp(-score)), 0.0)
        for k, t in enumerate(self.names):
            if t in SHOT_TAGS:
                out[:, k] = [SHOT_CHANCE * _is_shot(p) for p in self.paths]
        return out

    def why(self, n: int, k: int, least: float) -> str:
        """In words, what speaks most for this tag."""
        if self.names[k] in SHOT_TAGS:
            return tr("по името на файла")
        if self.alone[n, k] < least:
            return tr("по другите страници на документа")
        x = self.values[n, k]
        beside, like, _, text, seen, spoken, title, _, both = x * WEIGHTS
        nothing = float(_odds(np.zeros(1))[0])  # what `learned` is when no example is like it
        said = self.found.get((n, k), [])
        parts = {"beside": beside, "like": like - WEIGHTS[1] * nothing, "said": spoken + title + max(0.0, both - x[5] * WEIGHTS[8] * nothing), "text": text, "look": seen}
        best = max(parts, key=parts.get)
        if best == "said" and said:
            return tr("в заглавието има {words}" if title else "в текста има {words}", words=", ".join(f"„{w}“" for w in said[:3]))
        return {"beside": tr("на снимки от същите минути"), "text": tr("по смисъла на текста"), "look": tr("по вида")}.get(best, tr("прилича на документи с този таг"))


def _is_shot(path: str) -> bool:
    return bool(SHOT.search(Path(path).name))


def suggestions(conn: sqlite3.Connection, models: Models | None, look: str, least: float) -> dict[tuple[int, str], Suggestion] | None:
    """(image, tag) -> how likely it is and why. None when this way cannot be used now: there are no documents,
    or the models are not here and a name is new."""
    numbers = Numbers(conn, models, look)
    if not numbers.ready:
        return None
    chance, read = numbers.chances(), ocr.tagged_by_model(conn)
    out = {}
    for n, k in zip(*np.nonzero(chance >= least)):
        # whoever has read the whole document has chosen its tags; only what is sure is added to them
        if numbers.ids[n] not in read or chance[n, k] >= db.SURE:
            out[numbers.ids[n], numbers.names[k]] = Suggestion(round(float(chance[n, k]), 3), numbers.why(n, k, least))
    for i, path in conn.execute("SELECT id, path FROM images WHERE missing = 0 AND kind = 'photo'"):  # the name of the file is true for these too
        if _is_shot(path):
            out.update({(i, t): Suggestion(SHOT_CHANCE, tr("по името на файла")) for t in SHOT_TAGS & set(numbers.names)})
    return out
