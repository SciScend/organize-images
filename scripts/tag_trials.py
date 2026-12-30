"""Trial ways of suggesting tags for scripts/search_eval.py: all that speaks for a tag becomes one number, the chance that it is right.

    uv run --with onnxruntime==1.32.0 python scripts/search_eval.py tags app signals

`python scripts/tag_trials.py` prints the weights, learned on the whole development part. Nothing here is used by the gallery.
"""

from __future__ import annotations

import contextlib
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import search_eval as ev  # noqa: E402
import search_trials as trials  # noqa: E402

Tagged = dict[int, set[str]]  # image -> names of tags
Near = dict[int, np.ndarray]  # image -> how near it is to the name of every tag

SIGNALS = ("neighbours", "learned", "said", "examples", "text", "look", "look here")
MINUTES = 3
RIDGE = 0.3
SHOT, SHOT_TAGS, SHOT_CHANCE = re.compile(r"screen.?shot", re.I), {"скрийншот", "screenshot", "екранна снимка"}, 0.97


def learned(vectors: dict[int, np.ndarray], sure: Tagged, images: set[int], ridge: float = RIDGE) -> dict[tuple[int, str], float]:
    """Least squares with one solution for all tags: what the documents that the user has tagged say about the others.
    One example of a tag is enough. The answer is near 1 for a document like the examples and near the share of the tag for any other."""
    known, asked = sorted(i for i in sure if i in vectors), sorted(i for i in images if i in vectors)
    names = sorted({t for i in known for t in sure[i]})
    if not names or not asked:
        return {}
    a, b = (np.stack([vectors[i] for i in ids]).astype(np.float64) for ids in (known, asked))
    middle = a.mean(0)
    a, b = a - middle, b - middle
    has = np.array([[t in sure[i] for t in names] for i in known], float)
    share = has.mean(0)
    answer = b @ a.T @ np.linalg.solve(a @ a.T + ridge * np.eye(len(known)), has - share) + share
    return {(i, t): float(answer[row, col]) for row, i in enumerate(asked) for col, t in enumerate(names)}


def standing(near: Near) -> tuple[Near, Near]:
    """How far a name stands above its own middle over all documents; and then above the other names of the same document."""
    if not near:
        return {}, {}
    ids, rows = list(near), np.stack(list(near.values())).astype(np.float64)
    of_all = (rows - rows.mean(0)) / (rows.std(0) + 1e-6)
    here = (of_all - of_all.mean(1, keepdims=True)) / (of_all.std(1, keepdims=True) + 1e-6)
    return dict(zip(ids, of_all)), dict(zip(ids, here))


def fit(numbers: np.ndarray, right: np.ndarray, l2: float = 3e-3, steps: int = 60) -> np.ndarray:
    """Logistic regression by Newton's method: one weight for a column and one for nothing (the last)."""
    spread = numbers.std(0) + 1e-9
    x = np.c_[numbers / spread, np.ones(len(numbers))]
    w, keep = np.zeros(x.shape[1]), l2 * len(x) * np.eye(x.shape[1])
    keep[-1, -1] = 1e-9
    for _ in range(steps):
        p = 1 / (1 + np.exp(-np.clip(x @ w, -30, 30)))
        step = np.linalg.solve((x * (p * (1 - p))[:, None]).T @ x + keep, x.T @ (p - right) + keep @ w)
        w -= step
        if abs(step).max() < 1e-7:
            break
    return np.r_[w[:-1] / spread, w[-1]]


class Signals:
    """Every document gets a few numbers for every tag of the user, and from them one chance:

    neighbours  on which part of the images taken up to 3 minutes before or after this one the user has set the tag, and of one more
                that has none: one image beside says less than five
    learned     what the text says after the documents that the user has tagged
    said        all words of the name are in the text
    examples    on how many images the user has set the tag
    text        how near the name is to the text, compared with the other names
    look        how near the name is to the image, compared with the other documents
    look here   the same, compared with the other names
    """

    def __init__(self, corpus: trials.Corpus, names: dict[str, set[int]], texts: dict[int, np.ndarray], near_text: Near, near_look: Near, labels: ev.Labels,
                 documents: dict[int, str] | None = None):
        """names: every tag with the images that have it. texts: the middle of the vectors of every text. labels: where the weights are learned.
        documents: the document of every page, when other pages than those in `labels` are asked for."""
        self.corpus, self.names, self.texts, self.labels = corpus, names, texts, labels
        pages, of = defaultdict(set), documents or (labels.group["doc"] if labels else {})
        for i, doc in of.items():
            pages[doc].add(i)
        self.pages = {i: pages[doc] for i, doc in of.items()}
        self.col = {t: n for n, t in enumerate(names)}
        document = lambda near: {i: v for i, v in near.items() if corpus.images[i]["kind"] != "photo"}
        self.text, (self.look, self.look_here) = standing(document(near_text))[1], standing(document(near_look))
        self.when = {i: datetime.fromisoformat(x["taken"]).timestamp() if x["taken"] else x["mtime"] for i, x in corpus.images.items()}
        stems = lambda text: [set(trials.readings(w)) if not w.isascii() else {trials.english(w)} for w in trials.words(text)]
        self.words, self.name_words = {i: set().union(*stems(t)) for i, t in corpus.texts.items()}, {t: stems(t) for t in names}

    def __enter__(self) -> Signals:
        return self

    def __exit__(self, *_) -> None:
        pass

    def numbers(self, images: set[int], sure: Tagged) -> dict[tuple[int, str], list[float]]:
        """sure: the tags that the user has set. Those of `images` must not be among them. A tag that is only on pages
        of the same document is left out: before somebody tagged this document, nobody knew the name."""
        count, like = Counter(t for tags in sure.values() for t in tags), learned(self.texts, sure, images)
        kind = lambda i: self.corpus.images[i]["kind"]
        zero, out = np.zeros(len(self.names)), {}
        for i in images:
            close = [j for j in sure if j in self.when and abs(self.when[j] - self.when[i]) <= 60 * MINUTES and kind(j) == kind(i)]
            beside, text, look, here = Counter(t for j in close for t in sure[j]), self.text.get(i, zero), self.look.get(i, zero), self.look_here.get(i, zero)
            for t, col in self.col.items():
                if self.names[t] <= self.pages.get(i, {i}):
                    continue
                p = min(1.0, max(0.0, like.get((i, t), 0.0)))
                said = bool(self.name_words[t]) and all(word & self.words.get(i, set()) for word in self.name_words[t])
                out[i, t] = [beside[t] / (len(close) + 1), math.log((p + 0.01) / (1.01 - p)), float(said), math.log1p(count[t]), text[col], look[col], here[col]]
        return out

    def weights(self, sure: Tagged, without: set[int] = frozenset()) -> np.ndarray:
        """Learned on the documents of `labels`, each with its own tags hidden, except the ones that are asked for now."""
        rows, right = [], []
        for fold in self.labels.folds("doc"):
            fold = fold - without
            for (i, t), row in self.numbers(fold, {j: tags for j, tags in sure.items() if j not in fold}).items():
                if t not in self.labels.skip[i]:
                    rows.append(row)
                    right.append(t in self.labels.tags[i])
        return fit(np.array(rows), np.array(right, float))

    def tag(self, images: set[int], sure: Tagged, wrong: Tagged) -> dict[int, dict[str, float]]:
        w, out = self.weights(sure, images), defaultdict(dict)
        for (i, t), row in self.numbers(images, sure).items():
            out[i][t] = 1 / (1 + math.exp(-(float(np.dot(row, w[:-1])) + w[-1])))
        for i in images:
            for t in SHOT_TAGS & self.col.keys():
                out[i][t] = SHOT_CHANCE if SHOT.search(Path(self.corpus.images[i]["path"]).name) else 0.0
        return {i: {t: p for t, p in tags.items() if p >= self.least} for i, tags in out.items()}

    least = 0.4  # what is less likely is not suggested


def names_on_documents(corpus: Path) -> dict[str, set[int]]:
    """The tags that the user or a .md file has set on something else than photos. `документ` says only what the kind of the image says too."""
    on = defaultdict(set)
    with contextlib.closing(sqlite3.connect(f"file:{corpus / 'gallery.db'}?mode=ro", uri=True)) as conn:
        for t, i in conn.execute("SELECT t.name, i.id FROM image_tags it JOIN tags t ON t.id = it.tag_id JOIN images i ON i.id = it.image_id "
                                 "WHERE i.kind != 'photo' AND it.source IN ('manual', 'file') AND t.name != 'документ' ORDER BY t.name"):
            on[t].add(i)
    return dict(on)


def near(vectors: trials.Vectors, names: list[str]) -> Near:
    """The best piece of every image for every name."""
    asked, out = np.stack([vectors.vector(t) for t in names]), {}
    for i, row in zip(vectors.owner.tolist(), vectors.vectors @ asked.T):
        out[i] = np.maximum(out[i], row) if i in out else row
    return out


def signals(data: ev.Set, text: str = "bge-m3-int8", look: str = "siglip2-base", english: bool = True) -> Signals:
    """english: the name is compared with the image as it is and in English, because the present image model knows English best."""
    corpus = trials.Corpus(data.folder, "ppocr")
    names, to_english = names_on_documents(data.folder / "corpus"), trials.Translator(corpus, beams=1)
    vectors = trials.Vectors(corpus, text, size=500, overlap=100)
    images = trials.Vectors(corpus, look, "image", **({"say": lambda t: [t, f"a photo of {to_english(t).lower()}"]} if english else {}))
    pieces = defaultdict(list)
    for i, v in zip(vectors.owner.tolist(), vectors.vectors):
        pieces[i].append(v)
    middle = {i: trials.unit(np.mean(v, 0)) for i, v in pieces.items()}
    learn = ev.Labels(data.folder, "dev")
    return Signals(corpus, names, middle, near(vectors, list(names)), near(images, list(names)), learn, learn.group["doc"] | ev.Labels(data.folder, data.part).group["doc"])


TAGGERS = {"signals": signals}


if __name__ == "__main__":
    from gallery.__main__ import DEFAULT_DATA

    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DATA / "search-eval"
    way, (hand, _) = signals(ev.Set(folder, "dev")), ev.hand_tags(folder / "corpus")
    for signal, weight in zip((*SIGNALS, "always"), way.weights(hand)):
        print(f"{signal:12}{weight:8.3f}")
