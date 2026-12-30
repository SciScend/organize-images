"""Trial ways of searching for scripts/search_eval.py: what the gallery could do, before it is built.

    uv run --with transformers==5.27.1 --with sentence-transformers==6.3.0 --with torchvision \\
        --with bulstem --with simplemma python scripts/search_eval.py run words-lucene text-gemma

The vectors of the images and of the searches are kept in data/search-eval/cache/, so a run can be
repeated without the model. Nothing here is used by the gallery.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # numpy's threads go on turning after every product and slow the models down: 390 ms a search, not 230
import numpy as np  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

Found = dict[int, float]  # image -> score


# ---------------------------------------------------------------- what is searched

LOOK_ALIKE = str.maketrans("ABEKMHOPCTXYaeopcxykmhtbu", "АВЕКМНОРСТХУаеорсхукмнтьи")


def bulgarian_letters(text: str) -> str:
    """Corrects what a reader of Cyrillic that was not made for Bulgarian mixes up: Latin letters inside Cyrillic words,
    letters that Bulgarian does not have, and the soft sign, which in Bulgarian stands only before "о"."""

    def word(m: re.Match) -> str:
        w = m[0]
        if not re.search("[а-яА-Я]", w):
            return w
        w = re.sub("Ь(?![оО])", "Ъ", re.sub("ь(?![оО])", "ъ", w.translate(LOOK_ALIKE)))
        return w.translate(str.maketrans("ыэё", "ъее"))

    return re.sub(r"[^\W\d_]+", word, text)


class Corpus:
    """The images as the gallery knows them: path, kind, date, tags and text.

    reader: a folder in cache/ocr with a text file for every image, as another reader saw it. It replaces
    only the texts that nobody has checked."""

    def __init__(self, folder: Path, reader: str = ""):
        self.folder = Path(folder)
        with contextlib.closing(sqlite3.connect(f"file:{self.folder / 'corpus' / 'gallery.db'}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            self.images = {r["id"]: dict(r) for r in conn.execute(
                "SELECT id, path, kind, rotation, taken, mtime FROM images WHERE missing = 0 ORDER BY id")}
            self.texts = {r[0]: r[1] for r in conn.execute("SELECT image_id, text FROM ocr WHERE text != ''") if r[0] in self.images}
            self.tags: dict[int, list[str]] = defaultdict(list)
            for i, name in conn.execute("SELECT it.image_id, t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id ORDER BY t.name"):
                self.tags[i].append(name)
            if reader:
                checked = {i for i, in conn.execute("SELECT image_id FROM ocr WHERE file_mtime IS NOT NULL")}
                for file in (self.folder / "cache" / "ocr" / reader).glob("*.txt"):
                    if (i := int(file.stem)) in self.images and i not in checked:
                        self.texts[i] = bulgarian_letters(file.read_text("utf-8")).strip()
                self.texts = {i: t for i, t in self.texts.items() if t}

    @property
    def models(self) -> Path:
        return (self.folder / "corpus" / "models").resolve()

    def model(self, repo: str) -> Path:
        """The folder of a downloaded model: a snapshot may hold only a part of the files."""
        found = sorted((self.models / f"models--{repo.replace('/', '--')}" / "snapshots").glob("*/config.json"))
        if not found:
            raise SystemExit(f"{repo} is not in {self.models}")
        return found[-1].parent


def pieces(text: str, size: int = 1000, overlap: int = 150) -> list[tuple[str, int, int]]:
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


def chunks(text: str, size: int = 1000, overlap: int = 150) -> list[str]:
    return [piece for piece, _, _ in pieces(text, size, overlap)]


# ---------------------------------------------------------------- words

STOP = frozenset("""а аз ако ала бе без беше би бил била били било бъде бяха в вас ваш ваша ви вие във г ги го да дали до докато е едва
един една едно ето за зад защо защото и из или им има имат их й как каква какви какво както какъв като кога когато което които кой която
къде към ли м ме между ми мое мои мой моя му на над най нас наш наша наши не него нея ни ние но о около от отново по под пред през при с са
сам само се си след сме според сте съм със т така такъв там те тези ти то това този тук тя у ще я
a an and are as at be by do does for from has have how i in is it its me my of on or our that the their this to was were what when where which
who why with you your""".split())


def lucene(word: str) -> str:
    """The light stemmer of J. Savoy, as in Apache Lucene (BulgarianStemmer.java, Apache License 2.0)."""
    s = word
    if len(s) < 4:
        return s
    if len(s) > 5 and s.endswith("ища"):
        return s[:-3]
    if len(s) > 6 and s.endswith("ият"):
        s = s[:-3]
    elif len(s) > 5 and s.endswith(("ът", "то", "те", "та", "ия")) or len(s) > 4 and s.endswith("ят"):
        s = s[:-2]
    s = _plural(s)
    if len(s) > 3:
        s = s.removesuffix("я")
        if s.endswith(("а", "о", "е")):
            s = s[:-1]
    if len(s) > 4 and s.endswith("ен"):
        s = s[:-2] + "н"
    if len(s) > 5 and s[-2] == "ъ":
        s = s[:-2] + s[-1]
    return s


def _plural(s: str) -> str:
    if len(s) > 6:
        if s.endswith(("овци", "ове")):
            return s[:-3]
        if s.endswith("еве"):
            return s[:-3] + "й"
    if len(s) > 5:
        if s.endswith("ища"):
            return s[:-3]
        if s.endswith("та"):
            return s[:-2]
        if s.endswith("ци"):
            return s[:-2] + "к"
        if s.endswith("зи"):
            return s[:-2] + "г"
        if s[-3] == "е" and s[-1] == "и":
            return s[:-3] + "я" + s[-2]
    if len(s) > 4:
        if s.endswith("си"):
            return s[:-2] + "х"
        if s.endswith("и"):
            return s[:-1]
    return s


# nouns whose plural is another word
IRREGULAR = {form: name for name, forms in {
    "дете": "деца децата", "човек": "хора хората човеци", "око": "очи очите", "ухо": "уши ушите", "ръка": "ръце ръцете", "нога": "нозе нозете",
    "ден": "дни дните дена", "брат": "братя братята", "господин": "господа", "цвете": "цветя цветята"}.items() for form in forms.split()}


def bulgarian(word: str) -> str:
    """lucene() with the plurals that are another word, and with the sounds that change places: език and езици, хляб and хлебове."""
    s = lucene(IRREGULAR.get(word, word))
    if len(s) > 3 and s[-1] in "цзс":
        s = s[:-1] + {"ц": "к", "з": "г", "с": "х"}[s[-1]]
    return s.replace("я", "е") if len(s) > 3 else s


MORE_IRREGULAR = {form: name for name, forms in {
    "дете": "детето", "око": "окото", "ухо": "ухото", "крак": "крака краката", "ден": "деня денят", "господин": "господата", "път": "пътища пътищата",
    "край": "краища краищата", "вечер": "вечерта", "коляно": "колене коленете", "рамо": "рамене раменете"}.items() for form in forms.split()}


def readings(word: str) -> tuple[str, ...]:
    """The stem of every likely reading of a form. The end does not always say which one is right: заплата is заплат+а, къщата is къща+та,
    so both заплат and запл are kept, and two forms are of one word when they have a common stem."""
    word = MORE_IRREGULAR.get(word) or IRREGULAR.get(word, word)
    if len(word) < 4:
        return (word.replace("я", "е"),)
    forms = [word]
    if len(word) > 5 and word.endswith("ият"):
        forms = [word[:-3]]
    elif word.endswith(("ът", "ят")) or len(word) > 5 and word.endswith(("ите", "ото", "ето", "ята", "ете")):  # surely an article
        forms = [word[:-2]] if len(word) > 4 else forms
    elif len(word) > 4 and word.endswith("та") and word[-3] in "аеиоутщлнвдч" or len(word) > 5 and word.endswith("те"):
        forms.append(word[:-2])
    forms += [f[:-2] for f in forms if len(f) > 5 and f.endswith("ета") and f[:-2] not in forms]  # кучета, кучетата
    return tuple(dict.fromkeys(s for s in map(_without_ending, forms) if len(s) >= 3)) or (word,)


def _without_ending(s: str) -> str:
    """Without the ending of the number and the gender, and with the sounds that change made one: езици and език, хлебове and хляб."""
    if s.endswith(("овци", "ове", "еве")) and len(s) > 5:
        s = s[:-4] if s.endswith("овци") else s[:-3] + "й" * s.endswith("еве")
    elif s.endswith(("ия", "ие", "ии")) and len(s) > 4:
        s = s[:-2]
    elif s[-1] in "аеиояй" and len(s) > 3:
        s = s[:-1]
    if len(s) > 4 and (s.endswith(("ен", "ец")) or s[-2] == "ъ" and s[-1] not in "аеиоуъюя"):
        s = s[:-2] + s[-1]
    return (s[:-1] + {"ц": "к", "з": "г", "с": "х"}.get(s[-1], s[-1])).replace("я", "е")


def english(word: str) -> str:
    """Only the plural: the English words here are names of things."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


@functools.cache
def _bulstem():
    from bulstem.stem import BulStemmer

    return BulStemmer.from_file("stem-context-1", min_freq=2, left_context=1)


def _simplemma(word: str) -> str:
    import simplemma

    return simplemma.lemmatize(word, lang="bg").lower()


STEMMERS: dict[str, Callable[[str], str | tuple[str, ...]]] = {
    "none": lambda w: w,
    "lucene": lucene,
    "bg": bulgarian,
    "bg2": readings,
    "bulstem": lambda w: _bulstem().stem(w),
    "simplemma": _simplemma,
    "simplemma+lucene": lambda w: lucene(_simplemma(w)),
}

WORD = re.compile(r"[^\W_]+(?:[.,:/-](?=\d)[^\W_]+)*")  # 12.05.2019, 1234/56 and 3,50 stay together

MONTHS = {name: n // 3 + 1 for n, name in enumerate(
    """януар jan january февруар feb february март mar march април apr april май may мая юни jun june юли jul july август aug august
    септемвр sep september октомвр oct october ноемвр nov november декемвр dec december""".split())}
ROMAN = {name: n + 1 for n, name in enumerate("i ii iii iv v vi vii viii ix x xi xii".split())}
_month = "|".join(sorted(MONTHS, key=len, reverse=True))
DATES = [  # day, month, year, in the order of the groups
    (re.compile(r"(?<!\d)(?<!\d\.)(\d{1,2})[\s.,/-]{1,6}(\d{1,2}|[ivx]{1,4})[\s.,/-]{1,6}((?:19|20)\d\d)(?!\d)"), (1, 2, 3)),
    (re.compile(r"(?<![\d.])(\d{1,2})[./-](\d{1,2}|[ivx]{1,4})[./-](\d\d)(?![\d.])"), (1, 2, 3)),
    (re.compile(r"(?<!\d)((?:19|20)\d\d)-(\d\d)-(\d\d)(?!\d)"), (3, 2, 1)),
    (re.compile(rf"(?<!\d)(?:(\d{{1,2}})(?:-?[а-яa-z]{{2}})?\s+)?({_month})[а-я]*\.?,?\s+((?:19|20)\d\d)(?!\d)"), (1, 2, 3)),
    (re.compile(rf"\b({_month})[a-z]*\.?\s+(\d{{1,2}}),\s*((?:19|20)\d\d)(?!\d)"), (2, 1, 3)),
]
AMOUNT = re.compile(r"(?<![\w.,])(\d{1,3}(?:[ .,\u00a0]\d{3})+|\d+)(?:[.,](\d\d?))?(?![\d\w]|[.,]\d)")
SAME = {"лева": "лв", "лев": "лв", "bgn": "лв", "eur": "евро", "€": "евро", "euro": "евро", "euros": "евро"}


def words(text: str) -> list[str]:
    return WORD.findall(text.lower().replace("ѝ", "й"))


def dates(text: str) -> list[tuple[int, int, int, tuple[int, int]]]:
    """Every date in the text, in whatever way it is written: year, month, day (0 if it is not there), place."""
    text, out = text.lower().replace("х", "x"), []  # a Roman ten is often written with the Cyrillic letter
    for pattern, (day, month, year) in DATES:
        for m in pattern.finditer(text):
            d, y = int(m[day] or 0), int(m[year])
            n = MONTHS.get(m[month]) or ROMAN.get(m[month]) or (int(m[month]) if m[month].isdigit() else 0)
            y += 0 if y > 99 else 1900 if y > 40 else 2000
            if d <= 31 and 1 <= n <= 12 and not any(a < m.end() and m.start() < b for *_, (a, b) in out):
                out.append((y, n, d, m.span()))
    return out


def amounts(text: str) -> list[tuple[str, tuple[int, int]]]:
    """Every number that can be an amount, in one form: 3 268,00 and 3268.00 are 3268."""
    out = []
    for m in AMOUNT.finditer(text):
        whole, part = re.sub(r"\D", "", m[1]).lstrip("0") or "0", (m[2] or "").ljust(2, "0")
        out.append((whole if part == "00" else f"{whole},{part}", m.span()))
    return out


def letters(word: str) -> int:
    """Which letters a word has, one bit for each (some letters share a bit)."""
    return functools.reduce(lambda bits, c: bits | 1 << ord(c) % 64, word, 0)


def near(a: str, b: str, most: int) -> int | None:
    """The number of letters by which two words differ (two swapped letters are one difference), up to `most`."""
    if abs(len(a) - len(b)) > most:
        return None
    before, last = [], list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        now = [i]
        for j, y in enumerate(b, 1):
            cost = min(last[j] + 1, now[-1] + 1, last[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, before[j - 2] + 1)
            now.append(cost)
        if min(now) > most:
            return None
        before, last = last, now
    return last[-1] if last[-1] <= most else None


class Words:
    """SQLite FTS5 with BM25. Every word is stored as its stem, and a number also in parts.

    numbers: dates and amounts are found in whatever way they are written, a long number also inside another
    fuzzy: a word that nothing has is replaced by the words that differ in one or two letters
    power: how much an image loses that has only some of the words
    prefix: what a longer word that begins with the searched one is worth: торбички for торба
    tags_apart: the tags change all the time, so they are not in the index but are found by name at the moment of the search;
        a word of the name is then worth this many times its rarity
    paths_apart: the same for the words of the path. Only images with text are then in the index: most photos have none, and
        with them the average text is so short that BM25 takes almost everything from a long document
    even_numbers: a number, a date or an amount is worth the same in a long text and in a short one
    """

    def __init__(self, corpus: Corpus, stemmer: str = "lucene", weights: tuple = (4.0, 1.5, 1.0), cover: float = 0.0, stop: bool = True,
                 numbers: bool = False, fuzzy: bool = False, power: float = 0.0, prefix: float = 0.0, of_one: bool = False,
                 tags_apart: float = 0.0, paths_apart: float = 0.0, even_numbers: bool = False):
        began = time.perf_counter()
        self.stem = functools.cache(lambda w: (english(w),) if w.isascii() else (found,) if isinstance(found := STEMMERS[stemmer](w), str) else found)
        self.weights, self.cover, self.stop, self.numbers, self.fuzzy, self.power = weights, cover, stop, numbers, fuzzy, power
        self.prefix, self.of_one, self.even_numbers = prefix, of_one, even_numbers
        tags = {i: self.stems(" ".join(corpus.tags.get(i, []))) for i in corpus.images}
        paths = {i: self.stems(" ".join([Path(image["path"]).stem, *Path(image["path"]).parts[-4:-1]])) for i, image in corpus.images.items()}
        self.apart: list[tuple[float, dict[str, set[int]]]] = []  # what one word is worth, and the images that have it in a tag or in the path
        for worth, names in ((tags_apart, tags), (paths_apart, paths)):
            if worth:
                has = defaultdict(set)
                for i, name in names.items():
                    for word in name.split():
                        has[word].add(i)
                self.apart.append((worth, has))
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE VIRTUAL TABLE words USING fts5(tags, path, body, tokenize = \"unicode61 remove_diacritics 0 tokenchars './,:-'\")")
        rows = ((i, "" if tags_apart else tags[i], "" if paths_apart else paths[i], self.stems(corpus.texts.get(i, ""))) for i in corpus.images)
        self.conn.executemany("INSERT INTO words(rowid, tags, path, body) VALUES (?, ?, ?, ?)", (row for row in rows if any(row[1:])))
        self.conn.execute("CREATE VIRTUAL TABLE vocabulary USING fts5vocab(words, row)")
        self.plain = {i: " ".join(t.lower().split()) for i, t in corpus.texts.items()}
        self.n = len(corpus.images)
        self.took = time.perf_counter() - began

    def terms(self, word: str) -> list[str]:
        """The stems of a word, or a number with its parts: 12.05.2019 is also 12, 05 and 2019."""
        if word.isalpha():
            return [*self.stem(SAME.get(word, word) if self.numbers else word)]
        parts = re.split(r"[.,:/-]", word)
        return [word, *parts] if len(parts) > 1 else [word]

    def stems(self, text: str) -> str:
        out = [t for w in words(text) for t in self.terms(w)]
        if self.numbers:
            for y, m, d, _ in dates(text):
                out += [f"date{y}{m:02}{d:02}"] * bool(d) + [f"date{y}{m:02}", str(y)]
            out += [f"n{a}" for a, _ in amounts(text)]
        return " ".join(out)

    def asked(self, query: str) -> list[str]:
        """What is looked for. The stems of one word are together, with a space between them: any of them will do."""
        said, rest = [], query.lower()
        if self.numbers:
            for find, name in ((dates, lambda y, m, d, _: f"date{y}{m:02}" + (f"{d:02}" if d else "")),  # the amounts are looked for in what the dates leave
                               (amounts, lambda a, at: f"has:{rest[slice(*at)]}" if rest[slice(*at)].isdigit() and at[1] - at[0] >= 4 else f"n{a}")):
                for one in find(rest):
                    said.append(name(*one))
                    a, b = one[-1]
                    rest = rest[:a] + " " * (b - a) + rest[b:]
            said += [f"has:{w}" for w in words(rest) if sum(map(str.isdigit, w)) >= 4]
            rest = " ".join(w for w in words(rest) if sum(map(str.isdigit, w)) < 4)
        found = words(rest)
        kept = [w for w in found if not (self.stop and w in STOP)]
        if self.numbers and said:
            kept = [w for w in kept if SAME.get(w, w) not in ("лв", "евро")]
        return list(dict.fromkeys(said + [" ".join(self.terms(w)) if w.isalpha() else self.terms(w)[0] for w in kept or ([] if said else found)]))

    def rarity(self, found: int) -> float:
        """What a word is worth that so many images have."""
        return math.log(1 + (self.n - found + 0.5) / (found + 0.5))

    def one(self, term: str, corrected: bool = True) -> Found:
        """BM25 of one term. BM25 of several is the sum."""
        if term.startswith("has:"):  # a long number: inside another one, as an amount, or as a year
            word = term[4:]
            found = {i for i, t in self.plain.items() if word in t} | self._match(word).keys() | self._match("n" + word).keys()
            if self.even_numbers and (m := re.fullmatch(r"[^\W\d_]{1,4}(\d{5,})", word)):  # the letters before a number are often read as other ones
                found |= {i for i, t in self.plain.items() if m[1] in t}
            return dict.fromkeys(found, self.rarity(len(found)))
        found: Found = {}
        stems = term.split()
        for stem in stems:
            for i, s in self._match(stem).items():
                found[i] = max(found.get(i, 0), s)
        stems = [stem for stem in stems if stem.isalpha() and len(stem) >= 4]
        for stem in stems if self.prefix else ():
            for i, s in self._match(stem, "*").items():
                found.setdefault(i, self.prefix * s)
        if not found and self.fuzzy and corrected:
            for other, differs in (pair for stem in stems for pair in self.similar(stem)):
                for i, s in self._match(other).items():
                    found[i] = max(found.get(i, 0), s / (1 + differs))
        return found

    def _match(self, term: str, more: str = "") -> Found:
        found = {i: -s for i, s in self.conn.execute(
            f"SELECT rowid, bm25(words, {', '.join(map(str, self.weights))}) FROM words WHERE words MATCH ?", ('"' + term.replace('"', '""') + '"' + more,))}
        named = [(worth, set().union(*(ids for word, ids in has.items() if (word.startswith(term) if more else word == term)))) for worth, has in self.apart]
        rarity = self.rarity(len(set(found).union(*(ids for _, ids in named))))
        if self.even_numbers and any(map(str.isdigit, term)):
            found = dict.fromkeys(found, rarity)
        for worth, ids in named:
            for i in ids:
                found[i] = found.get(i, 0) + worth * rarity
        return found

    @functools.cached_property
    def known(self) -> list[str]:
        everywhere = {t for t, in self.conn.execute("SELECT term FROM vocabulary")}.union(*(has for _, has in self.apart))
        return [t for t in everywhere if t.isalpha() and len(t) >= 4]

    @functools.cached_property
    def shapes(self) -> tuple[np.ndarray, np.ndarray]:
        """The length and the letters of every known word."""
        return np.array([len(t) for t in self.known]), np.array([letters(t) for t in self.known], np.uint64)

    def similar(self, term: str) -> list[tuple[str, int]]:
        """One mistake changes the length by 1 at most and the letters by 2 at most, so only a few words have to be compared."""
        most, (length, has) = 1 if len(term) < 8 else 2, self.shapes
        maybe = np.flatnonzero((np.abs(length - len(term)) <= most) & (np.bitwise_count(has ^ np.uint64(letters(term))) <= 2 * most))
        found = [(t, d) for t in (self.known[n] for n in maybe) if (d := near(term, t, most))]
        return [(t, d) for t, d in found if d == min(d for _, d in found)]

    def scores(self, query: str, corrected: bool = True) -> Found:
        """BM25, only for images that have at least the share `cover` of the weight of the search:
        a rare word weighs more than a common one. With `of_one` 1 is the best that these words can give
        to an image that has all of them, so a search of which only one common word is found stays near 0.
        corrected: False leaves a word that nothing has unfound, also when it could be a mistake."""
        hits = [self.one(t, corrected) for t in self.asked(query)]
        weight = [self.rarity(len(h)) for h in hits]
        out, part = defaultdict(float), defaultdict(float)
        for h, w in zip(hits, weight):
            for i, s in h.items():
                out[i] += s
                part[i] += w
        whole, top = sum(weight) or 1, (max(out.values(), default=1) or 1) if self.of_one else 1
        return {i: s / top * (part[i] / whole) ** self.power for i, s in out.items() if part[i] / whole >= self.cover - 1e-9}


# ---------------------------------------------------------------- vectors

class Cache:
    """Vectors on the disk, by the name of what they belong to."""

    def __init__(self, path: Path):
        self.path, self.keys, self.vectors = path, [], None
        if path.is_file():
            with np.load(path, allow_pickle=False) as f:
                self.keys, self.vectors = f["keys"].tolist(), f["vectors"]
        self.at = {k: n for n, k in enumerate(self.keys)}

    def add(self, keys: list, vectors: np.ndarray) -> None:
        self.vectors = vectors if self.vectors is None else np.concatenate([self.vectors, vectors])
        self.keys += keys
        self.at = {k: n for n, k in enumerate(self.keys)}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = self.path.with_suffix(".new.npz")
        np.savez(fresh, keys=np.array(self.keys), vectors=self.vectors)
        fresh.replace(self.path)

    def get(self, keys: list) -> np.ndarray:
        return self.vectors[[self.at[k] for k in keys]]


@dataclass
class Model:
    """How a model from Hugging Face wants to be used, from its card."""
    repo: str
    query: str = ""      # what stands before a search
    passage: str = ""    # what stands before a text
    size: int = 0        # longer side of an image that is given to it; 0: it takes no images
    options: dict = field(default_factory=dict)
    images_per_batch: int = 8
    float32: bool = False  # breaks in half precision, which the neural processor uses
    file: str = ""         # for the processor (LiteRT-LM or ONNX Runtime): a file in the folder of the models
    places: int = 0        # and how many places of the text an image takes there
    mean: bool = False     # the middle of all words stands for a text, and not the first one (only with a file)


MODELS = {
    "gemma": Model("google/embeddinggemma-2", "task: search result | query: ", "title: none | text: ", 1024, {"config_kwargs": {"audio_config": None}}, float32=True),
    "lite70": Model("litert-community/embeddinggemma-2-text-vision-440m-litert-lm", "task: search result | query: ", "title: none | text: ", 768,
                    file="litert/eg2-440m.litertlm", places=70),
    "lite140": Model("litert-community/embeddinggemma-2-text-vision-440m-litert-lm", "task: search result | query: ", "title: none | text: ", 768,
                     file="litert/eg2-440m.litertlm", places=140),
    "harrier": Model("microsoft/harrier-oss-v1-0.6b", "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "),
    "harrier-270m": Model("microsoft/harrier-oss-v1-270m", "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "),
    "granite": Model("ibm-granite/granite-embedding-311m-multilingual-r2"),
    "granite-97m": Model("ibm-granite/granite-embedding-97m-multilingual-r2"),
    "qwen3": Model("Qwen/Qwen3-Embedding-0.6B", "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"),
    "bekko": Model("hotchpotch/bekko-embedding-v1-a25m"),
    "bge-m3": Model("BAAI/bge-m3", float32=True),
    "bge-m3-int8": Model("Xenova/bge-m3", file="onnx/bge-m3-xenova/model_int8.onnx"),
    "arctic-l": Model("Snowflake/snowflake-arctic-embed-l-v2.0", "query: ", file="onnx/arctic-l/model_int8.onnx"),
    "e5-base": Model("intfloat/multilingual-e5-base", "query: ", "passage: ", file="onnx/e5-base/model_int8.onnx", mean=True),
    "siglip2-base": Model("google/siglip2-base-patch16-224", size=448),
    "siglip2-large": Model("google/siglip2-large-patch16-256", size=512),
    "siglip2-so400m": Model("google/siglip2-so400m-patch14-384", size=768),
    "mexma": Model("visheratin/mexma-siglip2", size=1024),
    "mistral": Model("mistralai/Mistral-Multimodal-Embed-1B", size=768, options={"trust_remote_code": True}, images_per_batch=4),
}


class Fixed:
    """A model with inputs of one size, through OpenVINO. On the neural processor of an Intel laptop it is 10 to 20 times
    as fast as PyTorch on the same laptop, with the same vectors. Only to wait less here: TRIAL_DEVICE=NPU."""

    def __init__(self, path: Path, module, example: dict):
        import openvino
        import torch

        core = openvino.Core()
        core.set_property({"CACHE_DIR": str(path.parent / "cache")})
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            with torch.inference_mode():
                made = openvino.convert_model(module.eval(), example_input=example, input=[(k, list(v.shape)) for k, v in example.items()])
            openvino.save_model(made, path)
        self.names = list(example)
        self.compiled = core.compile_model(path, os.environ["TRIAL_DEVICE"], {"PERFORMANCE_HINT": "LATENCY"})

    def __call__(self, **inputs) -> np.ndarray:
        return self.compiled([inputs[k] for k in self.names])[0].copy()


def unit(vectors) -> np.ndarray:
    vectors = np.asarray(vectors, np.float32)
    return vectors / np.linalg.norm(vectors, axis=-1, keepdims=True)


class Encoder:
    """Turns texts and images into vectors of length 1."""

    def __init__(self, corpus: Corpus, name: str):
        self.corpus, self.spec, self.name = corpus, MODELS[name], name
        self.fixed = bool(os.environ.get("TRIAL_DEVICE")) and not self.spec.float32 and not self.spec.file
        self.made: dict[tuple, Fixed] = {}

    @functools.cached_property
    def path(self) -> Path:
        """Looked for only when a vector is missing: a run can be repeated after its model is deleted."""
        return self.corpus.models / self.spec.file if self.spec.file else self.corpus.model(self.spec.repo)

    @functools.cached_property
    def model(self):
        path = self.path
        if self.spec.file:
            return _Onnx(path, self.spec.mean) if path.suffix == ".onnx" else _Lite(path, self.spec.places)
        import torch

        torch.set_num_threads(int(os.environ.get("TRIAL_THREADS", 8)))
        if self.name == "mexma":
            return _Mexma(path)
        if "siglip" in self.name:
            return _Siglip(path)
        from sentence_transformers import SentenceTransformer

        return SentenceTransformer(str(path), device="cpu", model_kwargs={"dtype": torch.float32}, **self.spec.options)

    def _fixed(self, module, example: dict) -> Fixed:
        key = tuple(d for v in example.values() for d in v.shape[1:])
        if key not in self.made:
            path = self.path.parents[2] / "ov" / f"{self.name}-{'x'.join(map(str, key))}.xml"
            self.made[key] = Fixed(path, module, example)
        return self.made[key]

    def texts(self, texts: list[str], before: str = "", length: int = 512) -> np.ndarray:
        if self.fixed and not self.spec.size:
            return np.concatenate([self._text(before + t, length) for t in texts])
        if self.fixed and type(self.model) is _Siglip:
            return np.concatenate([self._said(t) for t in texts])
        return np.asarray(self.model.encode([before + t for t in texts], batch_size=8, normalize_embeddings=True, show_progress_bar=False), np.float32)

    def _text(self, text: str, length: int) -> np.ndarray:
        import torch

        tokens = self.model.tokenizer([text], padding="max_length", max_length=length, truncation=True, padding_side="right", return_tensors="pt")
        example = {k: tokens[k] for k in ("input_ids", "attention_mask")}
        state = self._fixed(_LastState(self.model[0].model), example)(**{k: v.numpy() for k, v in example.items()})[0]
        state, how = state[: int(tokens["attention_mask"].sum())], self.model[1].pooling_mode
        return unit(state[:1] if how == "cls" else state[-1:] if how == "lasttoken" else state.mean(0, keepdims=True))

    def _said(self, text: str) -> np.ndarray:
        """A search, for the text part of an image model."""
        tokens = self.model.processor(text=[text.lower()], padding="max_length", max_length=64, truncation=True, return_tensors="pt")["input_ids"]
        return unit(self._fixed(_TextPart(self.model.model), {"input_ids": tokens})(input_ids=tokens.numpy()))

    def images(self, images: list) -> np.ndarray:
        if self.fixed and isinstance(self.model, _Siglip):
            pixels = self.model.processor(images=images, return_tensors="pt")["pixel_values"]
            run = self._fixed(_ImagePart(self.model.model), {"pixel_values": pixels[:1]})
            return unit(np.concatenate([run(pixel_values=p[None]) for p in pixels.numpy()]))
        return np.asarray(self.model.encode(images, batch_size=self.spec.images_per_batch, normalize_embeddings=True, show_progress_bar=False), np.float32)


def _LastState(inner):
    import torch

    class Module(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.inner = inner

        def forward(self, input_ids, attention_mask):
            return self.inner(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state

    return Module()


def _ImagePart(inner):
    import torch

    class Module(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.inner = inner

        def forward(self, pixel_values):
            out = self.inner.get_image_features(pixel_values=pixel_values)
            return getattr(out, "pooler_output", out)

    return Module()


def _TextPart(inner):
    import torch

    class Module(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.inner = inner

        def forward(self, input_ids):
            out = self.inner.get_text_features(input_ids=input_ids)
            return getattr(out, "pooler_output", out)

    return Module()


class _Siglip:
    """SigLIP 2 as gallery/ai.py uses it, also for the larger ones."""

    def __init__(self, path: Path):
        from transformers import AutoModel, AutoProcessor

        self.model, self.processor = AutoModel.from_pretrained(path).eval(), AutoProcessor.from_pretrained(path)

    def encode(self, items: list, **_) -> np.ndarray:
        import torch

        with torch.inference_mode():
            if isinstance(items[0], str):
                inputs = self.processor(text=[t.lower() for t in items], padding="max_length", max_length=64, truncation=True, return_tensors="pt")
                out = self.model.get_text_features(**inputs)
            else:
                out = self.model.get_image_features(**self.processor(images=items, return_tensors="pt"))
        return unit(getattr(out, "pooler_output", out).float().numpy())


class _Lite:
    """EmbeddingGemma 2 as Google made it for processors, with weights of 4 and 8 bits: no PyTorch, no graphics card."""

    def __init__(self, path: Path, places: int):
        import litert_lm

        litert_lm.set_min_log_severity(litert_lm.LogSeverity.ERROR)
        cpu = litert_lm.Backend.CPU(thread_count=8)
        (path.parent / "cache").mkdir(exist_ok=True)
        self.engine = litert_lm.EmbeddingEngine(str(path), backend=cpu, vision_backend=cpu, cache_dir=str(path.parent / "cache"),
                                                vision_tokens_per_image=places, min_vision_tokens_per_image=places)
        self.image = litert_lm.Content.ImageBytes

    def encode(self, items: list, **_) -> np.ndarray:
        import io

        def content(item):
            if isinstance(item, str):
                return item
            data = io.BytesIO()
            item.convert("RGB").save(data, "JPEG", quality=95)
            return self.image(data.getvalue())

        return unit([self.engine.compute_embedding(content(item)).embedding for item in items])


class _Onnx:
    """A text model with weights of 8 bits through ONNX Runtime: no PyTorch."""

    def __init__(self, path: Path, mean: bool = False):
        import onnxruntime
        from tokenizers import Tokenizer

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = int(os.environ.get("TRIAL_THREADS", 4))
        # its threads would go on turning after every run and take the processor from PyTorch: one search then takes 1300 ms
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = onnxruntime.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(path.with_name("tokenizer.json")))
        self.tokenizer.enable_truncation(512)
        self.tokenizer.no_padding()
        self.mean, self.inputs = mean, {i.name for i in self.session.get_inputs()}

    def encode(self, items: list, **_) -> np.ndarray:
        out = []
        for item in items:
            ids = np.array([self.tokenizer.encode(item).ids], np.int64)
            given = {"input_ids": ids, "attention_mask": np.ones_like(ids), "token_type_ids": np.zeros_like(ids)}
            state = self.session.run(None, {k: v for k, v in given.items() if k in self.inputs})[0]
            out.append(state[0] if state.ndim == 2 else state[0].mean(0) if self.mean else state[0, 0])
        return unit(out)


class _Mexma(_Siglip):
    """MEXMA-SigLIP 2: the image part of SigLIP 2 with another text part, which knows 80 languages. It is written
    out here, after mexma_siglip.py of the model (MIT), so that no code from the repository has to run."""

    def __init__(self, path: Path):
        import torch
        from safetensors.torch import load_file
        from transformers import AutoTokenizer, SiglipImageProcessor, SiglipVisionConfig, SiglipVisionModel, XLMRobertaConfig, XLMRobertaModel

        weights = load_file(path / "model.safetensors")
        part = lambda name: {k.removeprefix(name + "."): v.float() for k, v in weights.items() if k.startswith(name + ".")}
        self.text = XLMRobertaModel(XLMRobertaConfig(vocab_size=250002, hidden_size=1024, num_hidden_layers=24, num_attention_heads=16, intermediate_size=4096,
                                                     max_position_embeddings=514, type_vocab_size=1, layer_norm_eps=1e-5), add_pooling_layer=False).eval()
        print("  text:", self.text.load_state_dict(part("text_model"), strict=False), file=sys.stderr)
        self.vision = SiglipVisionModel(SiglipVisionConfig(hidden_size=1152, intermediate_size=4304, num_hidden_layers=27, num_attention_heads=16,
                                                           image_size=512, patch_size=16)).eval()
        inner = getattr(self.vision, "vision_model", self.vision)
        print("  image:", inner.load_state_dict(part("vision_model"), strict=False), file=sys.stderr)
        self.head = part("text_projector")
        self.attention = torch.nn.MultiheadAttention(1024, 16, batch_first=True).eval()
        self.attention.load_state_dict({k.removeprefix("attention."): v for k, v in self.head.items() if k.startswith("attention.")})
        self.tokenizer, self.processor = AutoTokenizer.from_pretrained(path), SiglipImageProcessor.from_pretrained(path)
        self.model = self
        for module in (self.text, self.vision, self.attention):
            module.requires_grad_(False)

    def get_image_features(self, pixel_values):
        return self.vision(pixel_values=pixel_values).pooler_output

    def eval(self):
        return self

    def encode(self, items: list, **_) -> np.ndarray:
        import torch
        from torch.nn import functional as F

        with torch.inference_mode():
            if not isinstance(items[0], str):
                return unit(self.get_image_features(self.processor(images=items, return_tensors="pt")["pixel_values"]).numpy())
            h, tokens = self.head, self.tokenizer(items, padding=True, truncation=True, max_length=128, return_tensors="pt")
            state = self.text(input_ids=tokens["input_ids"], attention_mask=tokens["attention_mask"]).last_hidden_state
            x = self.attention(h["probe"].repeat(len(items), 1, 1), state, state)[0]
            y = F.silu(F.linear(F.layer_norm(x, (1024,), h["layernorm.weight"], h["layernorm.bias"], 1e-5), h["mlp.fc1.weight"], h["mlp.fc1.bias"]))
            x = x + F.linear(y, h["mlp.fc2.weight"], h["mlp.fc2.bias"])
            return unit(F.linear(x, h["projector.weight"], h["projector.bias"])[:, 0].numpy())


class Translator:
    """Bulgarian to English, for the text part of an image model that knows English best."""
    remember = True  # what was translated once

    def __init__(self, corpus: Corpus, repo: str = "Helsinki-NLP/opus-mt-bg-en", beams: int = 4):
        self.corpus, self.repo, self.beams = corpus, repo, beams
        self.file = corpus.folder / "cache" / f"{repo.split('/')[1]}{'' if beams == 4 else f'-{beams}'}.json"
        self.known = json.loads(self.file.read_text("utf-8")) if self.file.is_file() else {}

    @functools.cached_property
    def model(self):
        path = self.corpus.model(self.repo)
        from transformers import MarianMTModel, MarianTokenizer

        return MarianTokenizer.from_pretrained(path), MarianMTModel.from_pretrained(path).eval()

    def __call__(self, text: str) -> str:
        if not re.search("[а-я]", text.lower()):
            return text
        if text not in self.known or not self.remember:
            import torch

            tokenizer, model = self.model
            with torch.inference_mode():
                out = model.generate(**tokenizer([text], return_tensors="pt"), max_new_tokens=60, num_beams=self.beams)
            self.known[text] = tokenizer.decode(out[0], skip_special_tokens=True)
            if self.remember:
                self.file.parent.mkdir(parents=True, exist_ok=True)
                self.file.write_text(json.dumps(self.known, ensure_ascii=False, indent=0), "utf-8")
        return re.sub(r"^[\W_]+|[\W_]+$", "", self.known[text])  # the small model sometimes adds notes and full stops


def open_image(image: dict, size: int):
    """As the gallery opens it, turned the way the user turned it."""
    from gallery.ai import ImageModel

    im = ImageModel.load_image(image["path"], size)
    return im.rotate(-image["rotation"], expand=True) if im is not None and image["rotation"] else im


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


class Vectors:
    """Searching by the angle between vectors: of pieces of text, or of whole images.

    usual, much: from the closeness of an image so much of its average closeness to the usual searches is taken away. A page of
        noise is near to everything, and in a long text some piece is always near."""
    remember = True  # the vectors of what was asked once

    def __init__(self, corpus: Corpus, name: str, of: str = "text", size: int = 1000, overlap: int = 150, only: str = "", least: int = 10,
                 say: Callable[[str], list[str]] = lambda q: [q], usual: Iterable[str] = (), much: float = 0.75):
        self.corpus, self.encoder, self.spec, self.of, self.say = corpus, Encoder(corpus, name), MODELS[name], of, say
        folder = corpus.folder / "cache" / name
        self.asked = Cache(folder / "queries.npz")
        if of == "text":
            self.owner, self.pieces = [], []
            for i, text in corpus.texts.items():
                if sum(map(str.isalpha, text)) < least:  # a few letters that were read by mistake are near to every search
                    continue
                for piece in chunks(text, size, overlap):
                    self.owner.append(i)
                    self.pieces.append(piece)
            cache = Cache(folder / f"text-{size}-{overlap}.npz")
            self._fill(cache, dict.fromkeys(self.pieces), lambda part: self.encoder.texts(part, self.spec.passage), 64)
            self.vectors = cache.get(self.pieces)
        else:
            self.owner = [i for i, image in corpus.images.items() if not only or image["kind"] in only.split(",")]
            cache = Cache(folder / "images.npz")
            self._fill(cache, self.owner, self._images, 32)
            self.vectors = cache.get(self.owner)
        self.owner, self.much, self.usually = np.array(self.owner), much, {}
        near = [self.scores(phrase) for phrase in usual]
        self.usually = {i: sum(found[i] for found in near) / len(near) for i in near[0]} if near else {}

    def _images(self, ids: list[int]) -> np.ndarray:
        from PIL import Image

        opened = [open_image(self.corpus.images[i], self.spec.size) or Image.new("RGB", (64, 64), "gray") for i in ids]
        return self.encoder.images(opened)

    def _fill(self, cache: Cache, keys, make: Callable, step: int) -> None:
        todo, began = [k for k in keys if k not in cache.at], time.time()
        for n in range(0, len(todo), step):
            cache.add(todo[n:n + step], make(todo[n:n + step]))
            cache.save()
            print(f"  {self.encoder.name} {self.of} {n + len(todo[n:n + step])}/{len(todo)} {time.time() - began:.0f}s", file=sys.stderr, flush=True)

    def vector(self, query: str) -> np.ndarray:
        """The middle of everything that is said for this search: as it is written, translated, or both."""
        said = list(dict.fromkeys(self.say(query)))
        if not self.remember:
            return unit(self.encoder.texts(said, self.spec.query).mean(0))
        for text in said:
            if text not in self.asked.at:
                self.asked.add([text], self.encoder.texts([text], self.spec.query))
                self.asked.save()
        return unit(self.asked.get(said).mean(0))

    def scores(self, query: str) -> Found:
        """The best piece of every image."""
        near = self.vectors @ self.vector(query)
        best: Found = {}
        for i, s in zip(self.owner.tolist(), near.tolist()):
            if s > best.get(i, -2):
                best[i] = s
        return {i: s - self.much * self.usually[i] for i, s in best.items()} if self.usually else best


def by_best(found: Found) -> Found:
    """1 is the best of this search: the scores of two methods become alike."""
    top = max(found.values(), default=0)
    return {i: max(0.0, s) / top for i, s in found.items()} if top > 0 else {}


class Mix:
    """Words and vectors together, as a weighted sum. The vectors are first divided by their best score for this search;
    the words are already between 0 and 1 (Words, of_one)."""

    def __init__(self, words: Words, *vectors: tuple[Vectors, float]):
        self.words, self.vectors = words, vectors

    def scores(self, query: str) -> Found:
        out = defaultdict(float, self.words.scores(query))
        for way, weight in self.vectors:
            for i, s in by_best(way.scores(query)).items():
                out[i] += weight * s
        return {i: s for i, s in out.items() if s > 0}


PAGES = "document,other"  # the kinds of images that are no photos


def standing(found: Found) -> Found:
    """How far every score stands above the middle of this search, in standard deviations: the closeness to a text and
    the closeness to a photo become alike, although they are numbers of a different size."""
    all_of_them = np.fromiter(found.values(), float)
    middle, spread = (all_of_them.mean(), all_of_them.std() or 1.0) if found else (0.0, 1.0)
    return {i: (s - middle) / spread for i, s in found.items()}


class TagNames:
    """The names of the tags compared with the search by meaning, so that a search about a car finds what is tagged `автомобил`.
    Only for images that are no photos: most tags of the photos are guesses of the model and do harm here."""

    def __init__(self, corpus: Corpus, model: Vectors):
        self.model, self.names = model, sorted({t for tags in corpus.tags.values() for t in tags})
        at = {t: n for n, t in enumerate(self.names)}
        self.of = {i: [at[t] for t in tags] for i, tags in corpus.tags.items() if tags and corpus.images.get(i, {}).get("kind", "photo") != "photo"}
        self.vectors = np.stack([model.vector(t) for t in self.names]) if self.names else None

    def scores(self, query: str) -> Found:
        """How many standard deviations above the middle of all names, less one, is the nearest tag of an image."""
        if not self.of:
            return {}
        z = standing(dict(enumerate((self.vectors @ self.model.vector(query)).tolist())))
        return {i: best - 1 for i, names in self.of.items() if (best := max(z[n] for n in names)) > 1}


class OneList:
    """Documents and photos in one list: the words, and the better of the two distances - to the text of the image and to its look.
    `share`: how much one standard deviation counts beside the words, which are between 0 and 1. `name_share`: the same for the names of the tags.
    `pages`: the look of the documents, compared only among themselves - by another model, or the images that are pages, when the last of
    the vectors is their look too. A page with text is judged by both: `both` is what its text and its look count.
    `lift`: (over, times). When a search describes a photo, the right photos stand 4 to 7 deviations out, and in a search for a document no photo does.
    What a photo has over this is counted so many times more, or the documents that only have the words come first."""

    def __init__(self, words: Words, *vectors: Vectors, share: float = 0.1, names: TagNames | None = None, name_share: float = 0.02,
                 pages: Vectors | set[int] | None = None, both: tuple[float, float] = (1.0, 0.4), lift: tuple[float, float] = (0.0, 0.0)):
        self.words, self.vectors, self.share, self.names, self.name_share, self.pages, self.both = words, vectors, share, names, name_share, pages, both
        self.lift, self.together = lift, ThreadPoolExecutor(len(vectors))  # the models beside each other

    def scores(self, query: str) -> Found:
        far: Found = {}
        found = list(self.together.map(lambda way: way.scores(query), self.vectors))
        ways, (over, times) = [standing(f) for f in found], self.lift
        ways[1:] = [{i: z + times * max(0.0, z - over) for i, z in way.items()} for way in ways[1:]]
        for way in ways:
            for i, z in way.items():
                far[i] = max(z, far.get(i, z))
        if self.pages:
            look = {i: s for i, s in found[-1].items() if i in self.pages} if isinstance(self.pages, set) else self.pages.scores(query)
            for i, z in standing(look).items():
                far[i] = self.both[0] * ways[0][i] + self.both[1] * z if i in ways[0] else z
        said, named = self.words.scores(query), self.names.scores(query) if self.names else {}
        return {i: said.get(i, 0.0) + self.share * far.get(i, 0.0) + self.name_share * named.get(i, 0.0) for i in said.keys() | far.keys()}


# ---------------------------------------------------------------- what is shown

class Exact:
    """What the gallery finds today for the same words, with its own pattern for a word. The words that say nothing (къде, за) are left out,
    so nothing that it finds today is missing here."""

    def __init__(self, corpus: Corpus):
        self.tagged: dict[str, set[int]] = defaultdict(set)
        for i, names in corpus.tags.items():
            for name in names:
                self.tagged[name].add(i)
        self.images = set(corpus.images)
        self.paths = {i: image["path"].lower() for i, image in corpus.images.items()}
        self.texts = {i: " ".join(text.lower().split()) for i, text in corpus.texts.items()}

    def scores(self, query: str) -> tuple[set[int], set[int]]:
        """The images that have every word in a tag or in the path, and the images that have every word anywhere."""
        from gallery.db import _search_stem, parse_query, term_pattern

        terms = [term for _, word in parse_query(query)[0] if (term := word.strip(".,:;?!()"))]
        terms = [term for term in terms if term not in STOP] or terms
        named, anywhere = (set(self.images), set(self.images)) if terms else (set(), set())
        for term in sorted(terms, key=len, reverse=True):  # a long word is seldom, so the next ones look at few images
            has = re.compile(term_pattern(term)).search
            stem, soft = _search_stem(term)
            part = (stem[:-1] if soft else stem).split()[0] if term[0].isalpha() else term.split()[0]  # most are left out by this quick look
            tagged = set().union(*(ids for name, ids in self.tagged.items() if has(name)))
            here = anywhere & tagged | {i for i in anywhere if part in self.paths[i] and has(self.paths[i])}
            named &= here
            anywhere = here | {i for i in anywhere - here if part in self.texts.get(i, "") and has(self.texts[i])}
        return named, anywhere


class Shown:
    """The list as the page shows it. Sure is what scores `sure` or more, and whatever has every word of the search in its tags or in its path.
    A word that was taken for a mistake makes nothing sure: of the everyday words that no image has, one in four is near to another word.
    Near is what scores `least` or more, at most `most` images, and after them everything else that has all the words: what the gallery
    finds today is never lost, only put in order.

    The more images there are, the higher is the best score that something gets by chance. In parts of the archive with 200 to 1581 images
    the limit for the sure ones has to rise by 0.1 with every doubling, so that searches without an answer do not get a sure result more often.
    So it rises by `grow` above `GROWN` images. The score of the words alone hardly depends on their number."""

    GROWN = 1600

    def __init__(self, way: OneList | Words, corpus: Corpus, sure: float = 1.0, least: float = 0.4, most: int = 60, grow: float = 0.1):
        self.way, self.exact, self.least, self.most = way, Exact(corpus), least, most
        self.sure = sure + grow * math.log2(max(1.0, len(corpus.images) / self.GROWN))

    @property
    def vectors(self) -> tuple:
        return getattr(self.way, "vectors", ())

    @property
    def words(self) -> Words:
        return self.way if isinstance(self.way, Words) else self.way.words

    def scores(self, query: str) -> Found:
        """A sure result has 1 or more, a near one less."""
        score, said, plain = self.way.scores(query), self.words.scores(query), self.words.scores(query, corrected=False)
        guess = {i: s - plain.get(i, 0.0) for i, s in said.items() if s > plain.get(i, 0.0)}  # what the corrected words give
        named, anywhere = self.exact.scores(query)
        order = sorted(score.keys() | anywhere, key=lambda i: (-score.get(i, 0.0), i))
        out = {i: score[i] / self.sure for i in order if score.get(i, 0.0) - guess.get(i, 0.0) >= self.sure}
        out |= {i: 1 + (score.get(i, 0.0) + 10) / 1e5 for i in order if i in named and i not in out}
        near = [i for i in order if i not in out and score.get(i, 0.0) >= self.least][: self.most]
        below = lambda s: s / self.sure if s < 0.99 * self.sure else 0.99 + s / self.sure / 1e4
        return out | {i: below(score.get(i, 0.0)) for i in near + [i for i in order if i in anywhere and i not in out]}


# ---------------------------------------------------------------- methods

class Trial:
    """What scripts/search_eval.py asks: `with trial as t: t.search(query)`."""

    def __init__(self, make: Callable[[Corpus], object], folder: Path, reader: str = ""):
        self.corpus = Corpus(folder, reader)
        self.way = make(self.corpus)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def search(self, query: str) -> list[tuple[int, float]]:
        return best(self.way.scores(query))

    # for `search_eval.py cost`, which has a process of its own
    def forget(self) -> None:
        """From here on nothing is taken from what was asked before, as with a new search in life."""
        Vectors.remember = Translator.remember = False

    def index_cost(self, sample: int = 12) -> dict[str, float]:
        """Seconds that the work in the background takes: for one piece of text, for one image, for the index of the words."""
        out = {}
        for way in getattr(self.way, "vectors", [self.way]):
            if isinstance(way, Vectors) and len(way.owner):
                some = list(range(0, len(way.owner), max(1, len(way.owner) // sample)))[:sample]
                began = time.perf_counter()
                way.encoder.texts([way.pieces[n] for n in some], way.spec.passage) if way.of == "text" else way._images([int(way.owner[n]) for n in some])
                out[f"{way.of}_s"], out[f"{way.of}s"] = (time.perf_counter() - began) / len(some), len(way.owner)
        words = self.way if isinstance(self.way, Words) else getattr(self.way, "words", None)
        if isinstance(words, Words):
            out["words_s"] = words.took
        return out

    def disk(self) -> dict[str, int]:
        """Bytes: the files of the models and the vectors."""
        ways = [way for way in getattr(self.way, "vectors", [self.way]) if isinstance(way, Vectors)]
        files = {way.encoder.path: sum(f.resolve().stat().st_size for f in ([way.encoder.path, way.encoder.path.with_name("tokenizer.json")]
                 if way.encoder.path.is_file() else way.encoder.path.iterdir()) if f.is_file()) for way in ways}
        return {"models": sum(files.values()), "vectors": sum(way.vectors.nbytes for way in ways)}


def best(found: Found) -> list[tuple[int, float]]:
    return sorted(found.items(), key=lambda x: (-x[1], x[0]))


def _trial(make: Callable[[Corpus], object], reader: str = "") -> Callable:
    return lambda data: Trial(make, data.folder, reader)


def in_english(corpus: Corpus) -> Callable[[str], list[str]]:
    translate = Translator(corpus, beams=1)
    return lambda query: [translate(query)]


def in_both_languages(corpus: Corpus, beams: int = 4) -> Callable[[str], list[str]]:
    """A search as it is written and in English."""
    english_of = Translator(corpus, beams=beams)
    return lambda query: [query, english_of(query)]


def best_words(corpus: Corpus, **more) -> Words:
    """The words as they turned out best on the development part."""
    return Words(corpus, "bg", numbers=True, fuzzy=True, power=2, prefix=0.5, of_one=True, **more)


def final_words(corpus: Corpus) -> Words:
    """The words as the design wants them: the index holds only the texts, and the stems do not depend on the form."""
    return Words(corpus, "bg2", numbers=True, fuzzy=True, power=2, prefix=0.5, of_one=True, tags_apart=1.5, paths_apart=1.0, even_numbers=True)


def one_list(corpus: Corpus, text: str, look: str, english: bool = False, size: int = 500) -> OneList:
    """Words, the meaning of small pieces of the text, the look of the image and the names of the tags."""
    texts = Vectors(corpus, text, size=size, overlap=size // 5)
    images = Vectors(corpus, look, "image", **({"say": in_both_languages(corpus)} if english else {}))
    return OneList(best_words(corpus, tags_apart=1.5), texts, images, names=TagNames(corpus, texts))


def with_pages(corpus: Corpus, text: str, share: float = 0.15, both: tuple[float, float] = (1.0, 0.4), look: str = "siglip2-base") -> OneList:
    """What turned out best: words, the meaning of small pieces of the text without what is near to everything, and the look by the model that
    the gallery has, asked in English - of a photo among all images, of a page only among the pages. `look`: another model for the pages."""
    pages = {i for i, image in corpus.images.items() if image["kind"] in PAGES.split(",")} if look == "siglip2-base" else Vectors(corpus, look, "image", only=PAGES)
    return OneList(final_words(corpus), Vectors(corpus, text, size=500, overlap=100, usual=USUAL), Vectors(corpus, "siglip2-base", "image", say=in_english(corpus)),
                   pages=pages, share=share, both=both, lift=(4.0, 3.0))


METHODS: dict[str, Callable] = {
    # the texts that nobody has checked read by PP-OCRv5, as the design wants it; the last one is what it costs to stay with Tesseract
    "best-bekko-siglip2": _trial(lambda c: one_list(c, "bekko", "siglip2-base", english=True), "ppocr"),
    "best-lite70-siglip2": _trial(lambda c: one_list(c, "lite70", "siglip2-base", english=True), "ppocr"),
    "best-bge-m3-siglip2": _trial(lambda c: one_list(c, "bge-m3-int8", "siglip2-base", english=True), "ppocr"),
    "best-lite70": _trial(lambda c: one_list(c, "lite70", "lite70"), "ppocr"),
    "best-bekko-siglip2-tesseract": _trial(lambda c: one_list(c, "bekko", "siglip2-base", english=True)),
    "words": _trial(best_words),
    "words+tags-apart": _trial(lambda c: best_words(c, tags_apart=1.5)),
    "words-final": _trial(final_words, "ppocr"),
    # one list for documents and photos: with one model for texts and images, or with a small one for texts and the one the gallery has for images
    "all-lite70": _trial(lambda c: OneList(best_words(c, tags_apart=1.5), Vectors(c, "lite70"), Vectors(c, "lite70", "image"))),
    "all-bekko-siglip2": _trial(lambda c: OneList(best_words(c, tags_apart=1.5), Vectors(c, "bekko"), Vectors(c, "siglip2-base", "image", say=in_both_languages(c)))),
}
METHODS["final"] = _trial(lambda c: with_pages(c, "bge-m3-int8"), "ppocr")  # what the design wants
METHODS["final-tesseract"] = _trial(lambda c: with_pages(c, "bge-m3-int8"))  # the same before the texts are read by the new reader
METHODS["words-final-tesseract"] = _trial(final_words)
METHODS["design"] = _trial(lambda c: Shown(with_pages(c, "bge-m3-int8"), c), "ppocr")  # the same as the page shows it: only what is sure or near
METHODS["design-tesseract"] = _trial(lambda c: Shown(with_pages(c, "bge-m3-int8"), c))
METHODS["design-words"] = _trial(lambda c: Shown(final_words(c), c, sure=0.5, least=0.03, grow=0), "ppocr")  # without the models
METHODS["design-words-tesseract"] = _trial(lambda c: Shown(final_words(c), c, sure=0.5, least=0.03, grow=0))
METHODS["final-gemma"] = _trial(lambda c: with_pages(c, "bge-m3-int8", look="lite70"), "ppocr")  # the look of a page by EmbeddingGemma 2, which reads in the picture
for _name, _how in {"bekko": (0.15, (1.0, 0.7)), "lite70": (0.2, (1.0, 0.5)), "arctic-l": (0.2, (1.0, 0.5))}.items():  # with another model for the texts, each with its best weights
    METHODS[f"pages-{_name}"] = _trial(lambda c, n=_name, h=_how: with_pages(c, n, *h), "ppocr")
for _stemmer in STEMMERS:
    METHODS[f"words-{_stemmer}"] = _trial(lambda c, s=_stemmer: Words(c, s))
for _name, _options in {"n": {}, "nc": {"power": 1}, "nc2": {"power": 2}, "ncf": {"power": 1, "fuzzy": True}, "nc2f": {"power": 2, "fuzzy": True}}.items():
    METHODS[f"words+{_name}"] = _trial(lambda c, o=_options: Words(c, "lucene", numbers=True, **o))
for _name, _model in MODELS.items():
    if not _model.size or _name in ("gemma", "lite70"):
        METHODS[f"text-{_name}"] = _trial(lambda c, n=_name: Vectors(c, n))
        METHODS[f"mix-{_name}"] = _trial(lambda c, n=_name: Mix(best_words(c), (Vectors(c, n), 1.0)))
    if _model.size:
        METHODS[f"image-{_name}"] = _trial(lambda c, n=_name: Vectors(c, n, "image"))
        METHODS[f"page-{_name}"] = _trial(lambda c, n=_name: Vectors(c, n, "image", only=PAGES))
        METHODS[f"image-{_name}+en"] = _trial(lambda c, n=_name: Vectors(c, n, "image", say=in_both_languages(c)))
for _of, _only in (("image", ""), ("page", PAGES)):  # the look alone, asked as the design asks it
    METHODS[f"{_of}-siglip2-base-english"] = _trial(lambda c, o=_only: Vectors(c, "siglip2-base", "image", only=o, say=in_english(c)))
