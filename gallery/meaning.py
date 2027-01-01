"""The meaning of the texts and the look of the images, as vectors that can be compared with a search.

A text is cut in pieces of about 500 characters, and every piece becomes a vector (bge-m3). A search is near to an image
when it is near to one of its pieces. How an image looks is already a vector (SigLIP 2, see autotag.py), which is compared
with the search in English: this model knows it best.

The numbers were chosen by measuring, see docs/search-and-tagging-design.md.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import numpy as np

SIZE, OVERLAP = 500, 100    # characters of a piece, and how many of them the next one repeats
LEAST = 10                  # letters; fewer were read by mistake and are near to every search
MODEL = f"Xenova/bge-m3@4de13258 {SIZE}/{OVERLAP}"  # what the vectors in the database were made with
DIMENSIONS = 1024


# ---------------------------------------------------------------- the models

class TextModel:
    """bge-m3 with weights of 8 bits, through ONNX Runtime."""

    def __init__(self, weights: Path, tokenizer: Path):
        import onnxruntime
        from tokenizers import Tokenizer

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 4
        # its threads would go on turning after every run and take the processor from PyTorch: a search then takes 1300 ms
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = onnxruntime.InferenceSession(str(weights), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}
        self.tokenizer = Tokenizer.from_file(str(tokenizer))
        self.tokenizer.enable_truncation(512)
        self.tokenizer.no_padding()

    def vector(self, text: str) -> np.ndarray:
        """Of length 1. One text at a time: with others the short ones would be filled up."""
        ids = np.array([self.tokenizer.encode(text).ids], np.int64)
        given = {"input_ids": ids, "attention_mask": np.ones_like(ids)}
        state = self.session.run(None, {k: v for k, v in given.items() if k in self.inputs})[0]
        return _unit(state[0] if state.ndim == 2 else state[0, 0])


class Translator:
    """Bulgarian to English (opus-mt-bg-en)."""

    def __init__(self, folder: Path):
        from transformers import MarianMTModel, MarianTokenizer

        self.tokenizer = MarianTokenizer.from_pretrained(folder, local_files_only=True)
        self.model = MarianMTModel.from_pretrained(folder, local_files_only=True).eval()

    def english(self, text: str) -> str:
        import torch

        with torch.inference_mode():
            out = self.model.generate(**self.tokenizer([text], return_tensors="pt", truncation=True), max_length=60, num_beams=1)
        return self.tokenizer.decode(out[0], skip_special_tokens=True)


def _unit(vector) -> np.ndarray:
    vector = np.asarray(vector, np.float32)
    return vector / max(float(np.linalg.norm(vector)), 1e-12)


def look_words(text: str, translator) -> str:
    """How the model of the images is asked: in English, and in small letters, because it has learned only from these."""
    if re.search("[а-я]", text.lower()):
        # the small model sometimes adds signs around the translation
        text = re.sub(r"^[\W_]+|[\W_]+$", "", translator.english(text)) or text
    return text.lower()


# ---------------------------------------------------------------- the texts

def pieces(text: str, size: int = 500, overlap: int = 100) -> list[tuple[str, int, int]]:
    """Pieces of about `size` characters that end at the end of a line, each beginning with the last lines of the one before,
    and between which characters of the text each of them is. Inside a line the spaces are single, and empty lines are left out."""
    out: list[tuple[str, int, int]] = []
    now, at, begin = "", [], 0  # at: where in the text every character of `now` is
    add = lambda piece, where: out.append((piece, where[0], where[-1] + 1))
    for raw in text.splitlines(keepends=True):
        line, where = "", []
        for word in re.finditer(r"\S+", raw):
            if line:
                line, where = line + " ", [*where, begin + word.start() - 1]
            line, where = line + word[0], [*where, *range(begin + word.start(), begin + word.end())]
        begin += len(raw)
        while len(line) > size:  # a page without line ends
            cut = line.rfind(" ", 0, size) + 1 or size
            if now:
                add(now, at)
                now, at = "", []
            add(line[:cut], where[:cut])
            line, where = line[cut:], where[cut:]
        if now and line and len(now) + len(line) + 1 > size:
            add(now, at)
            tail = now[-overlap:] if overlap else ""
            keep = len(tail) - tail.find("\n") - 1 if "\n" in tail else 0  # only whole lines
            now, at = (now[-keep:], at[-keep:]) if keep else ("", [])
        if line:
            now, at = (f"{now}\n{line}", [*at, at[-1] + 1, *where]) if now else (line, where)
    if now:
        add(now, at)
    return out


def pending(conn: sqlite3.Connection) -> list[int]:
    """The images whose text waits for its vectors, the newest first."""
    from .db import _NEWEST

    return [r[0] for r in conn.execute(
        "SELECT i.id FROM ocr o JOIN images i ON i.id = o.image_id LEFT JOIN text_index x ON x.image_id = o.image_id "
        f"WHERE i.missing = 0 AND o.text != '' AND (x.image_id IS NULL OR x.vectors != ?) ORDER BY {_NEWEST}", (MODEL,))]


def ready(conn: sqlite3.Connection) -> dict[str, int]:
    """How many of all texts have their vectors."""
    done, total = conn.execute(
        "SELECT COALESCE(SUM(x.vectors = ?), 0), COUNT(*) FROM ocr o JOIN images i ON i.id = o.image_id "
        "LEFT JOIN text_index x ON x.image_id = o.image_id WHERE i.missing = 0 AND o.text != ''", (MODEL,)).fetchone()
    return {"done": done, "total": total}


def embed_texts(conn: sqlite3.Connection, model, progress: Callable[[int, int], None] | None = None,
                stopped: Callable[[], bool] = lambda: False, give_way: Callable[[], None] = lambda: None) -> int:
    """Make the vectors of all texts that wait, one image after the other. A stop in the middle of a text leaves nothing of
    it, and what is ready is not made again. Returns how many images were done."""
    done, ids = 0, pending(conn)
    for i in ids:
        row = conn.execute("SELECT text FROM ocr WHERE image_id = ?", (i,)).fetchone()
        text, parts = row[0] if row else "", []
        for piece, start, stop in pieces(text) if sum(map(str.isalpha, text)) >= LEAST else ():
            give_way()
            if stopped():
                return done
            parts.append((start, stop, model.vector(piece).tobytes()))
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            now = conn.execute("SELECT text FROM ocr WHERE image_id = ?", (i,)).fetchone()
            if now and now[0] == text:  # if somebody has corrected it meanwhile, it waits for the next time
                conn.execute("DELETE FROM text_vectors WHERE image_id = ?", (i,))
                conn.executemany("INSERT INTO text_vectors(image_id, part, start, stop, vec) VALUES (?, ?, ?, ?, ?)",
                                 [(i, n, *part) for n, part in enumerate(parts)])
                conn.execute("INSERT INTO text_index(image_id, vectors) VALUES (?, ?) ON CONFLICT(image_id) DO UPDATE SET vectors = excluded.vectors", (i, MODEL))
        done += 1
        if progress:
            progress(done, len(ids))
        if stopped():
            break
    return done


# ---------------------------------------------------------------- phrases that are always the same

# What people ask a gallery for, in general. A text that is near to all of this says nothing by being near to a search.
USUAL = [phrase.strip() for phrase in """
    снимка, документ, къща, кола, куче, котка, дете на люлка, зимна планина, река и мост, бележка с телефон, как се сменя крушка, кога е рожденият ден,
    фактура за ток, гаранционна карта, касова бележка от магазин, писмо от банката, договор за работа, заявление, удостоверение, пълномощно,
    рецепта за супа, меню, билет за влак, карта на града, паркинг, велосипед, хладилник, перална машина, ключ за вратата, инструменти, цветя на балкона,
    дърво в парка, гора през есента, плаж, залез, облаци, сняг пред входа, огън, свещ, маса с храна, плодове, домати, хляб, кафе, бутилка вино, книга,
    тетрадка, учебник по математика, екран на телефон, съобщение за грешка, парола за интернет, настройки, видео, музика, концерт, група хора, семейство,
    портрет, баба и дядо, рокля, обувки, очила, чанта, часовник, пари, лекарства, преглед при лекар, болница, изследване, зъболекар, застраховка, данък,
    глоба, полиция, съд, общината, училище, университет, работа, среща на 12 май 2019, 15.03.2018, 2500 лева, колко струва ремонтът, кой го е подписал,
    къде е паркирана колата, номер 48213, photo, document, house, car, dog, cat on a chair, mountain in winter, river, beach, sunset, birthday, wedding,
    group of people, portrait, food on a table, recipe for soup, electricity bill, receipt, warranty card, letter from the bank, work contract,
    certificate, train ticket, map, password, error message, phone screen, settings, how to change a light bulb, when is the meeting, doctor appointment,
    medicine, insurance, tax, school, book, shoes, flowers, tree, snow, bicycle, washing machine, tools, keys, music
""".replace("\n", " ").split(",")]


def phrases(conn: sqlite3.Connection, texts: list[str], model: str, make: Callable[[list[str]], np.ndarray], kind=np.float32) -> np.ndarray:
    """The vectors of these phrases. make: for the ones that are not known yet, which are then kept."""
    known = {t: np.frombuffer(v, kind) for t, v in conn.execute(
        f"SELECT text, vec FROM phrase_vectors WHERE model = ? AND text IN ({','.join('?' * len(texts))})", (model, *texts))}
    if missing := [t for t in dict.fromkeys(texts) if t not in known]:
        known.update(zip(missing, np.asarray(make(missing), kind)))
        with conn:
            conn.executemany("INSERT OR REPLACE INTO phrase_vectors(text, model, vec) VALUES (?, ?, ?)", [(t, model, known[t].tobytes()) for t in missing])
    return np.stack([known[t] for t in texts])


def usual(conn: sqlite3.Connection, model=None) -> np.ndarray | None:
    """The vectors of the usual searches; None when they are not made yet and there is no model."""
    if model is None and conn.execute("SELECT COUNT(*) FROM phrase_vectors WHERE model = ?", (MODEL,)).fetchone()[0] < len(set(USUAL)):
        return None
    return phrases(conn, USUAL, MODEL, lambda texts: np.stack([model.vector(t) for t in texts]))


class LookTexts:
    """Stands for the model of the images where only its texts are needed. A description that was compared once is known,
    so a changed tag does not load the model again."""

    def __init__(self, conn: sqlite3.Connection, name: str, borrow: Callable):
        """borrow: gives the model itself, to be used with `with`."""
        self.conn, self.name, self.borrow = conn, name, borrow

    def _numbers(self) -> tuple[float, float]:
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'look_scale'").fetchone()
        name, scale, bias = row[0].rsplit(" ", 2) if row else ("", 0, 0)
        if name != self.name:
            with self.borrow() as model:
                scale, bias = model.scale, model.bias
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('look_scale', ?)", (f"{self.name} {scale!r} {bias!r}",))
        return float(scale), float(bias)

    @property
    def scale(self) -> float:
        return self._numbers()[0]

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        def make(missing: list[str]) -> np.ndarray:
            with self.borrow() as model:
                return model.embed_texts(missing)

        return phrases(self.conn, texts, self.name, make)

    def probs(self, images: np.ndarray, texts: np.ndarray) -> np.ndarray:
        scale, bias = self._numbers()
        return 1.0 / (1.0 + np.exp(-(images @ texts.T * scale + bias)))


# ---------------------------------------------------------------- everything at once

ONE_LOOK, FAR, TIMES = 0.4, 4.0, 3.0    # what the look of a page counts beside its text; a photo this far out counts that many times more
FEW = 200     # of fewer numbers the middle says nothing, so it is the one of a real gallery
TEXTS, PHOTOS, PAGES = (0.0599, 0.0445), (0.0224, 0.0249), (0.0367, 0.0200)
USUALLY = 0.75  # how much of the usual closeness is taken away
LIKE = 0.4      # how much of the best result is added to the search
SOON, NEXT = 300, 50           # pages of one document are photographed within so many seconds; nobody takes more of one thing
SAME_TEXT, SAME_LOOK = 0.8, 0.85  # and their vectors are at least so close


def standing(x: np.ndarray, known: tuple[float, float]) -> np.ndarray:
    """How far every number stands above the middle, in standard deviations: the closeness to a text and
    the closeness to a photo become alike, although they are numbers of a different size."""
    middle, spread = (x.mean(), x.std() or 1.0) if len(x) >= FEW else known
    return (x - middle) / spread


class Space:
    """The vectors of all images that are not missing, in memory. It is never changed, only made again."""

    def __init__(self, conn: sqlite3.Connection, kinds: dict[int, str], times: dict[int, int], look: str, usual: np.ndarray):
        """times: when each image was taken, in seconds."""
        self.ids = np.array(sorted(kinds), np.int64)
        self.photo = np.array([kinds[i] == "photo" for i in self.ids.tolist()], bool)
        self.at = {i: n for n, i in enumerate(self.ids.tolist())}
        rows = [r for r in conn.execute(
            "SELECT v.image_id, v.start, v.stop, v.vec FROM text_vectors v JOIN text_index x ON x.image_id = v.image_id AND x.vectors = ? "
            "ORDER BY v.image_id, v.part", (MODEL,)) if r[0] in self.at]
        self.pieces = np.frombuffer(b"".join(r[3] for r in rows), np.float32).reshape(len(rows), -1) if rows else np.zeros((0, DIMENSIONS), np.float32)
        self.places = [(r[1], r[2]) for r in rows]
        owner = np.array([self.at[r[0]] for r in rows], np.int64)
        self.texts, self.first = np.unique(owner, return_index=True)  # the images with pieces, and where theirs begin
        self.usually = self._nearest(self.pieces @ usual.T).mean(axis=1) if rows else np.zeros(0, np.float32)
        rows = [r for r in conn.execute("SELECT image_id, vec FROM embeddings WHERE model = ? AND length(vec) > 0 ORDER BY image_id", (look,)) if r[0] in self.at]
        self.seen = np.array([self.at[r[0]] for r in rows], np.int64)
        self.looks = np.frombuffer(b"".join(r[1] for r in rows), np.float16).astype(np.float32).reshape(len(rows), -1) if rows else np.zeros((0, 1), np.float32)
        self.pairs = self._mates(np.array([times[i] for i in self.ids.tolist()], np.int64))

    def _mates(self, times: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Pairs of images of one thing: pages of a document or photos of a view that were taken one after the other."""
        which = [np.zeros(0, np.int64)]
        pairs = ([*which], [*which])
        whole = np.add.reduceat(self.pieces, self.first, axis=0) if len(self.first) else self.pieces
        whole /= np.maximum(np.linalg.norm(whole, axis=1, keepdims=True), 1e-12)
        for of, vectors, same, photos in ((self.texts, whole, SAME_TEXT, False), (self.seen, self.looks, SAME_LOOK, True)):
            mine = np.flatnonzero(self.photo[of] == photos)
            mine = mine[np.argsort(times[of[mine]], kind="stable")]
            for step in range(1, min(NEXT, len(mine) - 1) + 1):
                a, b = mine[:-step], mine[step:]
                soon = times[of[b]] - times[of[a]] <= SOON
                if not soon.any():
                    break
                a, b = a[soon], b[soon]
                close = np.einsum("ij,ij->i", vectors[a], vectors[b]) >= same
                pairs[0].append(of[a[close]])
                pairs[1].append(of[b[close]])
        a, b = map(np.concatenate, pairs)
        return np.concatenate([a, b]), np.concatenate([b, a])

    def best_mate(self, scores: np.ndarray) -> np.ndarray:
        """For every image the best score among the others of the same thing; its own when there are none."""
        best = np.where(np.bincount(self.pairs[0], minlength=len(scores)) > 0, -np.inf, scores)
        np.maximum.at(best, self.pairs[0], scores[self.pairs[1]])
        return best

    def numbers(self, by: dict[int, float]) -> np.ndarray:
        """For every image its number here, 0 when it has none."""
        out, there = np.zeros(len(self.ids)), [(self.at[i], x) for i, x in by.items() if i in self.at]
        if there:
            at, x = zip(*there)
            out[list(at)] = x
        return out

    def _nearest(self, near: np.ndarray) -> np.ndarray:
        return np.maximum.reduceat(near, self.first, axis=0)

    def near(self, text: np.ndarray, look: np.ndarray, seen: np.ndarray | None = None) -> Near:
        """text, look: the vectors of what is searched. seen: how near the looks are, when that is known."""
        out = {"text": np.full(len(self.ids), np.nan), "look": np.full(len(self.ids), np.nan) if seen is None else seen}
        pieces = self.pieces @ text
        if len(self.texts):
            out["text"][self.texts] = standing(self._nearest(pieces) - USUALLY * self.usually, TEXTS)
        if seen is None and len(self.seen):
            close, page = self.looks @ look, ~self.photo[self.seen]
            z = standing(close, PHOTOS)
            out["look"][self.seen] = z + TIMES * np.maximum(0, z - FAR)
            if page.any():  # pages are compared only among themselves
                out["look"][self.seen[page]] = standing(close[page], PAGES)
        by_look = np.where(np.isnan(out["look"]), 0.0, out["look"])
        both = np.where(self.photo, np.fmax(out["text"], out["look"]), np.where(np.isnan(out["text"]), by_look, out["text"] + ONE_LOOK * by_look))
        return Near(self, np.nan_to_num(both), out["text"], out["look"], pieces, (text, look))


class Near:
    """How near every image is to one search."""

    def __init__(self, space: Space, far: np.ndarray, text: np.ndarray, look: np.ndarray, pieces: np.ndarray,
                 asked: tuple[np.ndarray, np.ndarray]):
        self.space, self.far, self.text, self.look, self.pieces, self.asked = space, far, text, look, pieces, asked

    def _piece(self, n: int) -> int:
        """The nearest piece of the n-th image, which has a text."""
        k = int(np.searchsorted(self.space.texts, n))
        start = int(self.space.first[k])
        stop = int(self.space.first[k + 1]) if k + 1 < len(self.space.first) else len(self.pieces)
        return start + int(self.pieces[start:stop].argmax())

    def and_like(self, n: int) -> Near:
        """The same search, and a little for what the n-th image says: a document has the words that belong to the matter,
        and whoever searches has written only a few of them. A photo says nothing more, so for it nothing changes."""
        if self.space.photo[n] or np.isnan(self.text[n]):
            return self
        text, look = self.asked
        return self.space.near(_unit(text + LIKE * self.space.pieces[self._piece(n)]), look, self.look)

    def why(self, image: int) -> tuple[int, int] | str | None:
        """The place of the nearest piece of the text, or "look" when that says more. None: neither is known."""
        n = self.space.at.get(image)
        if n is None:
            return None
        text, look = self.text[n], self.look[n]
        if not np.isnan(look) and (np.isnan(text) or look * (1 if self.space.photo[n] else ONE_LOOK) > text):
            return "look"
        if np.isnan(text):
            return None
        return self.space.places[self._piece(n)]
