"""The words of the texts, for a search that puts the best results first.

Every word is stored as its stem, so "договорът" also finds "договори", and dates, amounts and numbers in one form,
so "5 март 2021" also finds "05.03.2021". SQLite keeps the texts in the table `words` (FTS5) and says how well one of them
fits a word (BM25). The words of the tags and of the paths are kept in memory: they change all the time, and among
the texts they would make the average text so short that long documents lose.

The rules were chosen by measuring, see docs/search-and-tagging-design.md. When they change, VERSION changes too,
and all texts are put in the table again.
"""

from __future__ import annotations

import functools
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import numpy as np

VERSION = "1"
Found = dict[int, float]  # image -> how well it fits

# words that say nothing about what is searched
STOP = frozenset("""а аз ако ала бе без беше би бил била били било бъде бяха в вас ваш ваша ви вие във г ги го да дали до докато е едва
един една едно ето за зад защо защото и из или им има имат их й как каква какви какво както какъв като кога когато което които кой която
къде към ли м ме между ми мое мои мой моя му на над най нас наш наша наши не него нея ни ние но о около от отново по под пред през при с са
сам само се си след сме според сте съм със т така такъв там те тези ти то това този тук тя у ще я
a an and are as at be by do does for from has have how i in is it its me my of on or our that the their this to was were what when where which
who why with you your""".split())


# forms that are another word than the name of the thing
IRREGULAR = {form: name for name, forms in {
    "дете": "деца децата детето", "човек": "хора хората човеци", "око": "очи очите окото", "ухо": "уши ушите ухото", "ръка": "ръце ръцете",
    "нога": "нозе нозете", "крак": "крака краката", "ден": "дни дните дена деня денят", "брат": "братя братята", "господин": "господа господата",
    "цвете": "цветя цветята", "път": "пътища пътищата", "край": "краища краищата", "вечер": "вечерта", "коляно": "колене коленете",
    "рамо": "рамене раменете"}.items() for form in forms.split()}


def readings(word: str) -> tuple[str, ...]:
    """The stem of every likely reading of a form. The end does not always say which one is right: заплата is заплат+а, къщата is къща+та,
    so both заплат and запл are kept, and two forms are of one word when they have a common stem."""
    word = IRREGULAR.get(word, word)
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
# not a part of a longer number or of a date; between the dots of a filled form (..4 750.00..) and right before the currency (150лв) it is one
AMOUNT = re.compile(r"(?<![\w,])(?<!\d\.)(\d{1,3}(?:[ .,\u00a0]\d{3})+|\d+)(?:[.,](\d\d?))?(?:(?=(?i:лв|лева|bgn|eur|евро))|(?![\d\w]|[.,]\d))")
SAME = {"лева": "лв", "лев": "лв", "bgn": "лв", "eur": "евро", "euro": "евро", "euros": "евро"}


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


# ---------------------------------------------------------------- the table

@functools.cache
def _stem(word: str) -> tuple[str, ...]:
    return (english(word),) if word.isascii() else readings(word)


def terms(word: str) -> list[str]:
    """The stems of a word, or a number with its parts: 12.05.2019 is also 12, 05 and 2019."""
    if word.isalpha():
        return [*_stem(SAME.get(word, word))]
    parts = re.split(r"[.,:/-]", word)
    return [word, *parts] if len(parts) > 1 else [word]


def stems(text: str) -> list[str]:
    """What stands for a text in the table."""
    out = [t for w in words(text) for t in terms(w)]
    for y, m, d, _ in dates(text):
        out += [f"date{y}{m:02}{d:02}"] * bool(d) + [f"date{y}{m:02}", str(y)]
    return out + [f"n{a}" for a, _ in amounts(text)]


def fill(conn: sqlite3.Connection, batch: int = 200) -> int:
    """Put every text that waits in the table. Returns how many there were. Whoever changes a text only has to
    write it: the triggers of the database say that it waits."""
    done = 0
    waiting = ("SELECT o.image_id, o.text FROM ocr o JOIN images i ON i.id = o.image_id LEFT JOIN text_index x ON x.image_id = o.image_id "
               "WHERE i.missing = 0 AND (x.image_id IS NULL OR x.words != ?) LIMIT ?")
    while conn.execute(waiting, (VERSION, 1)).fetchone():  # mostly nothing waits, and then nobody has to wait for the right to write
        with conn:
            conn.execute("BEGIN IMMEDIATE")  # what is read here is not changed before it is written
            rows = conn.execute(waiting, (VERSION, batch)).fetchall()
            conn.executemany("DELETE FROM words WHERE rowid = ?", [(i,) for i, _ in rows])
            conn.executemany("INSERT INTO words(rowid, body) VALUES (?, ?)", [(i, " ".join(found)) for i, text in rows if (found := stems(text))])
            conn.executemany("INSERT INTO text_index(image_id, words) VALUES (?, ?) ON CONFLICT(image_id) DO UPDATE SET words = excluded.words",
                             [(i, VERSION) for i, _ in rows])
        done += len(rows)
    return done


# ---------------------------------------------------------------- a search

class Term(NamedTuple):
    """One thing that is looked for."""
    said: str   # as it is written in the search
    find: str   # stems of one word with a space between them, any of which will do; or a date, an amount, a number


class Hit(NamedTuple):
    term: Term
    found: Found
    weight: float          # how rare it is
    others: tuple[str, ...]  # when nothing has the word: the stems that are close to it and were looked for instead


def asked(query: str) -> list[Term]:
    said, rest = [], query.lower()

    def amount(whole: str, at: tuple[int, int]) -> str:
        digits = rest[slice(*at)]
        return f"has:{digits}" if digits.isdigit() and len(digits) >= 4 else f"n{whole}"

    for find, name in ((dates, lambda y, m, d, _: f"date{y}{m:02}" + (f"{d:02}" if d else "")), (amounts, amount)):
        for one in find(rest):  # the amounts are looked for in what the dates leave
            a, b = one[-1]
            said.append(Term(rest[a:b], name(*one)))
            rest = rest[:a] + " " * (b - a) + rest[b:]
    digits = lambda w: sum(map(str.isdigit, w))
    found = words(rest)
    said += [Term(w, f"has:{w}") for w in found if digits(w) >= 4]
    found = [w for w in found if digits(w) < 4]
    kept = [w for w in found if w not in STOP]
    if said:
        kept = [w for w in kept if SAME.get(w, w) not in ("лв", "евро")]
    said += [Term(w, " ".join(terms(w)) if w.isalpha() else w) for w in kept or ([] if said else found)]
    first: dict[str, Term] = {}
    for term in said:
        first.setdefault(term.find, term)
    return [*first.values()]


class Names:
    """The words of the tags or of the paths, in memory. `worth`: what one of them is worth beside a word in a text."""

    def __init__(self, worth: float, names: Iterable[tuple[int, str]]):
        self.worth, self.has = worth, defaultdict(set)
        for i, name in names:
            for stem in _name_stems(name):
                self.has[stem].add(i)

    def __call__(self, stem: str, begins: bool) -> set[int]:
        """The images that have this stem, or a longer one that begins with it."""
        if not begins:
            return self.has.get(stem, set())
        return set().union(*(ids for word, ids in self.has.items() if word.startswith(stem)))


@functools.lru_cache(maxsize=100_000)
def _name_stems(name: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(stems(name)))


def of_path(path: str) -> str:
    """The words of a path that say something: the name of the file and the last three folders."""
    parts = Path(path).parts
    return " ".join([Path(path).stem, *parts[-4:-1]])


BEGINS = 0.5  # what a longer word that begins with the searched one is worth: торбички for торба


class Words:
    """All that has to be known for a search by words, except the table itself. It is never changed, only made again.

    images: how many there are; texts: image -> its text in small letters with single spaces."""

    def __init__(self, conn: sqlite3.Connection, images: int, tags: Names, paths: Names, texts: dict[int, str]):
        self.images, self.names, self.texts = images, (tags, paths), texts
        known = {t for t, in conn.execute("SELECT term FROM words_known")}.union(tags.has, paths.has)
        self.known = [t for t in known if t.isalpha() and len(t) >= 4]
        self.lengths = np.array([len(t) for t in self.known], np.int64)
        self.shapes = np.array([letters(t) for t in self.known], np.uint64)

    def rarity(self, found: int) -> float:
        """What a word is worth that so many images have."""
        return math.log(1 + (self.images - found + 0.5) / (found + 0.5))

    def hits(self, conn: sqlite3.Connection, query: str) -> list[Hit]:
        out = []
        for term in asked(query):
            found, others = self._one(conn, term.find)
            out.append(Hit(term, found, self.rarity(len(found)), others))
        return out

    def _one(self, conn: sqlite3.Connection, find: str) -> tuple[Found, tuple[str, ...]]:
        if find.startswith("has:"):  # a long number: inside another one, as an amount, or as a year
            number = find[4:]
            found = {i for i, t in self.texts.items() if number in t} | self._match(conn, number).keys() | self._match(conn, "n" + number).keys()
            if m := re.fullmatch(r"[^\W\d_]{1,4}(\d{5,})", number):  # the letters before a number are often read as other ones
                found |= {i for i, t in self.texts.items() if m[1] in t}
            return dict.fromkeys(found, self.rarity(len(found))), ()
        found, others = {}, []
        for stem in find.split():
            for i, s in self._match(conn, stem).items():
                found[i] = max(found.get(i, 0), s)
        long = [stem for stem in find.split() if stem.isalpha() and len(stem) >= 4]
        for stem in long:
            for i, s in self._match(conn, stem, begins=True).items():
                found.setdefault(i, BEGINS * s)
        if not found:
            for other, differs in (pair for stem in long for pair in self.similar(stem)):
                others.append(other)
                for i, s in self._match(conn, other).items():
                    found[i] = max(found.get(i, 0), s / (1 + differs))
        return found, tuple(others)

    def _match(self, conn: sqlite3.Connection, stem: str, begins: bool = False) -> Found:
        """What one stem gives to every image that has it: in a text BM25, in a tag or in the path as much as it is rare."""
        found = {i: -s for i, s in conn.execute("SELECT rowid, bm25(words) FROM words WHERE words MATCH ?",
                                                ('"' + stem.replace('"', '""') + '"' + "*" * begins,))}
        named = [(names.worth, names(stem, begins)) for names in self.names]
        rarity = self.rarity(len(set(found).union(*(ids for _, ids in named))))
        if any(map(str.isdigit, stem)):  # a number is worth the same in a long text and in a short one
            found = dict.fromkeys(found, rarity)
        for worth, ids in named:
            for i in ids:
                found[i] = found.get(i, 0) + worth * rarity
        return found

    def similar(self, stem: str) -> list[tuple[str, int]]:
        """The known words that differ in the fewest letters. One mistake changes the length by 1 at most and
        the letters by 2 at most, so only a few words have to be compared."""
        most = 1 if len(stem) < 8 else 2
        maybe = np.flatnonzero((np.abs(self.lengths - len(stem)) <= most) & (np.bitwise_count(self.shapes ^ np.uint64(letters(stem))) <= 2 * most))
        found = [(t, d) for t in (self.known[n] for n in maybe) if (d := near(stem, t, most))]
        return [(t, d) for t, d in found if d == min(d for _, d in found)]

    def scores(self, hits: list[Hit], corrected: bool = True) -> tuple[Found, Found]:
        """How well every image fits, 0 to 1, and which share of the search it has. A rare word is a larger share than
        a common one, and an image that has only a part loses the square of it.
        corrected: False leaves a word that nothing has unfound, also when another one is close to it."""
        out, part, whole = defaultdict(float), defaultdict(float), 0.0
        for h in hits:
            there = corrected or not h.others
            weight = h.weight if there else self.rarity(0)
            whole += weight
            for i, s in h.found.items() if there else ():
                out[i] += s
                part[i] += weight
        top, whole = max(out.values(), default=0) or 1, whole or 1
        share = {i: p / whole for i, p in part.items()}
        return {i: s / top * share[i] ** 2 for i, s in out.items()}, share
