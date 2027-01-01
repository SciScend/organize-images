"""Measure how well the gallery finds images and tags documents, on a private set of searches.

    uv run python scripts/search_eval.py all                 # everything again: runs, scores, tags, readers, costs
    uv run python scripts/search_eval.py run app             # only the results of some methods
    uv run python scripts/search_eval.py score --by type     # tables from the stored results
    uv run python scripts/search_eval.py compare app hybrid  # is the difference real, or luck
    uv run python scripts/search_eval.py pool --out work.txt # results that nobody has judged yet
    uv run python scripts/search_eval.py judge work.txt marks.txt
    uv run python scripts/search_eval.py cost app            # time, memory and disk
    uv run python scripts/search_eval.py cost app --images 10000   # the same with a larger, invented gallery
    uv run python scripts/search_eval.py tags                # precision and recall of the suggested tags
    uv run python scripts/search_eval.py weights             # learn the weights of gallery/suggest.py again
    uv run python scripts/search_eval.py reader              # how many words of the checked pages the gallery reads
    uv run python scripts/search_eval.py lost mode=exact mode=meaning   # what the app finds when it is asked in the first way and not in the second

The trials in scripts/search_trials.py need more than the gallery has, so with them the one command for everything is

    uv run --with onnxruntime==1.32.0 --with bulstem --with simplemma python scripts/search_eval.py all

The set is private: it stays in data/search-eval/, which is not in git (another folder: --data).

- queries.tsv      id, part, type, lang, need, query. The part is `dev` or `held`.
- judgements.tsv   query, image, grade: 2 what is sought, 1 acceptable, 0 no.
- documents.tsv    image, part, topic, doc, type, date, issuer, amount, tags, skip: set by reading the image,
                   before the tags of the app and of the user were seen. The tags in `skip` are not counted.
- notes.tsv        image, a few words about it. Only to help who judges.
- pages.tsv        image, part, how (`print` or `hand`): pages with a checked text, for measuring a reader.
- corpus/          a data folder of the gallery (gallery.db, texts/), frozen. The photos are only read.
- runs/<part>/     what each method found: query, rank, image, score.
- tag-runs/<part>/ what each method said about the documents: image, name (tag or a field), value, score.
- cache/ocr/<reader>/ what a reader saw on an image, a .txt file for each.
- held.log         every use of the held-out part.

Every command works on the development part. `--part held` is for the final numbers, once, and is
written down in held.log. The method `app` is the gallery itself: a copy of the corpus is brought up to
date by the code in this folder and asked through its API, so the numbers follow the code. The other
methods are the trials in scripts/search_trials.py.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import random
import re
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEPTH = 100   # results kept for every search
TOP = 10      # results that are looked at
NOTHING = ("none", "nophoto")  # types of searches without a right answer
LOOKS = ("photo", "nophoto")   # searches that say what is seen on a photo

Run = dict[str, list[tuple[int, float]]]   # search -> images with a score, the best first
Grades = dict[str, dict[int, int]]         # search -> image -> grade


# ---------------------------------------------------------------- files

def read_tsv(path: Path) -> list[dict[str, str]]:
    lines = path.read_text("utf-8").splitlines()
    names = lines[0].split("\t")
    return [dict(zip(names, line.split("\t"), strict=True)) for line in lines[1:] if line]


def write_tsv(path: Path, names: Iterable[str], rows: Iterable[Iterable]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["\t".join(names), *("\t".join(str(x) for x in row) for row in rows)]
    fresh = path.with_name(path.name + ".new")
    fresh.write_text("\n".join(lines) + "\n", "utf-8")
    fresh.replace(path)  # a stopped program leaves the old file, not half of the new one


class Set:
    """The folder with the searches, the judgements and the results."""

    def __init__(self, folder: Path, part: str = "dev"):
        self.folder, self.part = Path(folder), part

    @property
    def queries(self) -> list[dict[str, str]]:
        return [q for q in read_tsv(self.folder / "queries.tsv") if self.part == "all" or q["part"] == self.part]

    @property
    def grades(self) -> Grades:
        out: Grades = defaultdict(dict)
        if (path := self.folder / "judgements.tsv").is_file():
            for r in read_tsv(path):
                out[r["query"]][int(r["image"])] = int(r["grade"])
        return dict(out)

    @property
    def notes(self) -> dict[int, str]:
        path = self.folder / "notes.tsv"
        return {int(r["image"]): r["note"] for r in read_tsv(path)} if path.is_file() else {}

    def runs(self) -> Path:
        return self.folder / "runs" / self.part

    def stored(self) -> list[str]:
        return sorted(p.stem for p in self.runs().glob("*.tsv"))

    def read_run(self, method: str) -> Run:
        out: Run = defaultdict(list)
        for r in read_tsv(self.runs() / f"{method}.tsv"):
            out[r["query"]].append((int(r["image"]), float(r["score"])))
        return dict(out)

    def write_run(self, method: str, run: Run) -> None:
        write_tsv(self.runs() / f"{method}.tsv", ("query", "rank", "image", "score"),
                  ((q, n, image, f"{score:.6g}") for q, found in run.items() for n, (image, score) in enumerate(found[:DEPTH], 1)))

    def note_held(self, what: str) -> None:
        with open(self.folder / "held.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{what}\n")


# ---------------------------------------------------------------- numbers for searches

def dcg(grades: list[int]) -> float:
    return sum((2 ** g - 1) / math.log2(n + 2) for n, g in enumerate(grades))


def measure(ranked: list[int], grades: dict[int, int], k: int = TOP) -> dict[str, float]:
    """One search with a right answer. Recall is out of what fits in the first k places, so that
    a search with 60 good images can also reach 1."""
    good = {i for i, g in grades.items() if g > 0}
    top = ranked[:k]
    hits = sum(i in good for i in top)
    first = next((n for n, i in enumerate(ranked, 1) if i in good), None)
    ideal = dcg(sorted((g for g in grades.values() if g > 0), reverse=True)[:k])
    return {
        "recall": hits / min(k, len(good)),
        "ndcg": dcg([grades.get(i, 0) for i in top]) / ideal,
        "mrr": 1 / first if first else 0.0,
        "precision": hits / len(top) if top else 0.0,
        "shown": len(top),
        "judged": sum(i in grades for i in top) / len(top) if top else 1.0,
    }


def score(run: Run, queries: list[dict], grades: Grades) -> dict[str, dict[str, float]]:
    """search -> its numbers. A search without a right answer has only `false`, how many of
    the first ten places are taken, and `any`, whether anything was shown."""
    out = {}
    for q in queries:
        ranked = [i for i, _ in run.get(q["id"], [])]
        mine = grades.get(q["id"], {})
        if q["type"] in NOTHING and not any(mine.values()):
            out[q["id"]] = {"false": len(ranked[:TOP]), "any": float(bool(ranked))}
        elif any(mine.values()):
            out[q["id"]] = measure(ranked, mine)
        # else: nobody has found the answer yet, so there is nothing to compare with
    return out


def mean(values: Iterable[float]) -> float:
    values = list(values)
    return sum(values) / len(values) if values else float("nan")


def resample(needs: dict[str, list[str]], value: Callable[[list[str]], float], times: int = 2000, seed: int = 1) -> tuple[float, float, float]:
    """95% interval of a mean over searches, and how often it is not above 0. What is drawn is
    the need and not the search: the same wish in Bulgarian and in English is not two proofs."""
    rng, groups, seen = random.Random(seed), list(needs.values()), []
    for _ in range(times):
        x = value([q for g in rng.choices(groups, k=len(groups)) for q in g])
        if not math.isnan(x):
            seen.append(x)
    seen.sort()
    return seen[int(0.025 * len(seen))], seen[int(0.975 * len(seen)) - 1], sum(x <= 0 for x in seen) / len(seen)


def by_need(queries: list[dict]) -> dict[str, list[str]]:
    out = defaultdict(list)
    for q in queries:
        out[q["need"]].append(q["id"])
    return dict(out)


def summary(scores: dict[str, dict[str, float]], queries: list[dict]) -> dict[str, float]:
    ids = [q["id"] for q in queries]
    answered = [scores[i] for i in ids if "recall" in scores.get(i, {})]
    empty = [scores[i] for i in ids if "false" in scores.get(i, {})]
    out = {name: mean(s[name] for s in answered) for name in ("recall", "ndcg", "mrr", "precision", "shown", "judged")}
    return {"n": len(answered), **out, "n_none": len(empty), "any": mean(s["any"] for s in empty), "false": mean(s["false"] for s in empty)}


def groups(run: Run, queries: list[dict], grades: Grades) -> dict[str, float]:
    """For a list that says what is sure (a score of 1 or more) and what is only near: does it keep its word?"""
    right, found, sure, near, wrong, shown = [], [], [], [], [], []
    for q in queries:
        mine, results = grades.get(q["id"], {}), run.get(q["id"], [])
        certain = [i for i, s in results if s >= 1]
        if any(mine.values()):
            judged = [mine[i] > 0 for i in certain if i in mine]
            right += [mean(judged)] * bool(judged)
            found.append(any(judged))
            sure.append(len(certain))
            near.append(len(results) - len(certain))
        elif q["type"] in NOTHING:
            wrong.append(bool(certain))
            shown.append(len(results))
    return {"right": mean(right), "found": mean(found), "sure": mean(sure), "near": mean(near), "wrong": mean(wrong), "shown": mean(shown)}


SURE_HEAD = ("method", "right among the sure", "searches with a right sure one", "sure", "near", "none: with a sure one", "none: shown")
HEAD = ("method", "n", "R@10", "nDCG@10", "MRR", "P@10", "shown", "judged", "none: n", "any", "false@10")


def row(name: str, s: dict[str, float]) -> list[str]:
    number = lambda x, digits=3: "-" if math.isnan(x) else f"{x:.{digits}f}"
    return [name, str(s["n"]), number(s["recall"]), number(s["ndcg"]), number(s["mrr"]), number(s["precision"]), number(s["shown"], 1),
            number(s["judged"], 2), str(s["n_none"]), number(s["any"], 2), number(s["false"], 1)]


def sure_row(name: str, s: dict[str, float]) -> list[str]:
    number = lambda x, digits: "-" if math.isnan(x) else f"{x:.{digits}f}"
    return [name, *(number(s[k], digits) for k, digits in (("right", 2), ("found", 2), ("sure", 1), ("near", 1), ("wrong", 2), ("shown", 1)))]


def table(head: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    rows = [list(head), *(list(r) for r in rows)]
    wide = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    line = lambda r: "| " + " | ".join(x.ljust(w) if c == 0 else x.rjust(w) for c, (x, w) in enumerate(zip(r, wide))) + " |"
    return "\n".join([line(rows[0]), "|" + "|".join("-" * (w + 1) + ("-" if c == 0 else ":") for c, w in enumerate(wide)) + "|", *map(line, rows[1:])])


def compare(a: dict[str, dict[str, float]], b: dict[str, dict[str, float]], queries: list[dict]) -> list[list[str]]:
    """How much better b is than a on these searches, search by search."""
    rows, asked = [], [q["id"] for q in queries]
    for name in ("recall", "ndcg", "mrr"):
        diff = {i: b[i][name] - a[i][name] for i in asked if name in a.get(i, {}) and name in b.get(i, {})}
        needs = {n: ids for n, ids in ((n, [i for i in ids if i in diff]) for n, ids in by_need(queries).items()) if ids}
        low, high, not_above = resample(needs, lambda ids: mean(diff[i] for i in ids))
        rows.append([name, f"{mean(diff.values()):+.3f}", f"{low:+.3f} .. {high:+.3f}", f"{not_above:.3f}",
                     str(sum(d > 1e-9 for d in diff.values())), str(sum(d < -1e-9 for d in diff.values()))])
    return rows


# ---------------------------------------------------------------- judging without knowing the method

def pool(runs: list[Run], queries: list[dict], grades: Grades, k: int = TOP) -> dict[str, list[int]]:
    """The first k results of all methods that have no grade yet, in an order that says nothing."""
    out = {}
    for q in queries:
        fresh = {i for run in runs for i, _ in run.get(q["id"], [])[:k]} - set(grades.get(q["id"], {}))
        if fresh:
            out[q["id"]] = sorted(fresh)
            random.Random(q["id"]).shuffle(out[q["id"]])
    return out


def write_pool(path: Path, work: dict[str, list[int]], queries: list[dict], notes: dict[int, str]) -> None:
    text = {q["id"]: q["query"] for q in queries}
    lines = []
    for q, images in work.items():
        lines += [f"# {q}\t{text[q]}", *(f"{q}\t{i}\t{notes.get(i, '')}" for i in images)]
    path.write_text("\n".join(lines) + "\n", "utf-8")


def read_marks(text: str) -> dict[str, dict[int, int]]:
    """Lines like `q017 2: 12 45 1: 778`; a search with no good image is `q017` alone."""
    out: dict[str, dict[int, int]] = {}
    for line in text.splitlines():
        words = line.split("#")[0].split()
        if not words:
            continue
        marks, grade = out.setdefault(words[0], {}), None
        for w in words[1:]:
            if w.endswith(":"):
                grade = int(w[:-1])
            else:
                marks[int(w)] = grade
        if None in marks.values() or not set(marks.values()) <= {0, 1, 2}:
            raise ValueError(f"a mark is 0, 1 or 2: {line}")
    return out


def judge(folder: Path, work: str, marks: str) -> tuple[int, list[str]]:
    """Add the grades of a pool. What was in the pool of a marked search and has no mark is a 0.
    A grade that is already there is not changed, only named."""
    shown = defaultdict(list)
    for line in work.splitlines():
        if line and not line.startswith("#"):
            q, image = line.split("\t")[:2]
            shown[q].append(int(image))
    given, old, odd, added = read_marks(marks), Set(folder).grades, [], 0
    for q, mine in given.items():
        if extra := set(mine) - set(shown[q]) - set(old.get(q, {})):
            odd.append(f"{q}: not in the pool, but taken: {sorted(extra)}")
        for i in {*shown[q], *mine}:
            grade = mine.get(i, 0)
            if (was := old.setdefault(q, {}).setdefault(i, grade)) != grade:
                odd.append(f"{q}: {i} has {was} already, not {grade}")
            else:
                added += 1
    write_tsv(folder / "judgements.tsv", ("query", "image", "grade"), ((q, i, g) for q in sorted(old) for i, g in sorted(old[q].items())))
    return added, odd + [f"{q}: in the pool, but not marked" for q in shown if q not in given]


def sheets(folder: Path, work: dict[str, list[int]], corpus: Path, only: Callable[[dict], bool], cell: int = 260, columns: int = 7) -> int:
    """One picture for every search with small copies of its images, each with its number."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(f"file:{corpus / 'gallery.db'}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        info = {r["id"]: dict(r) for r in conn.execute("SELECT id, path, rotation, kind FROM images")}
    font, made = ImageFont.load_default(18), 0
    for q, images in work.items():
        images = [i for i in images if only(info[i])]
        if not images:
            continue
        paper = Image.new("RGB", (columns * cell, -(-len(images) // columns) * (cell + 22)), "white")
        draw = ImageDraw.Draw(paper)
        for n, i in enumerate(images):
            x, y = n % columns * cell, n // columns * (cell + 22)
            try:
                with Image.open(info[i]["path"]) as im:
                    im.draft("RGB", (cell * 2, cell * 2))
                    im = ImageOps.exif_transpose(im).convert("RGB").rotate(-info[i]["rotation"], expand=True)
                    im.thumbnail((cell - 4, cell - 4))
                    paper.paste(im, (x, y + 22))
            except OSError:
                pass
            draw.text((x + 4, y), str(i), "black", font)
        paper.save(folder / f"{q}.jpg", quality=80)
        made += 1
    return made


# ---------------------------------------------------------------- the gallery itself

class App:
    """The gallery of this folder, over a copy of the corpus, asked through its API."""

    def __init__(self, data: Set, fresh: bool = False, params: str = "", settings: dict[str, str] | None = None, images: int = 0):
        self.corpus, self.home, self.params = data.folder / "corpus", data.folder / "work" / "app", params
        self.fresh, self.settings, self.images = fresh, settings or {}, images

    def __enter__(self) -> App:
        from gallery import db
        from gallery.autotag import AutoTagger
        from gallery.server import serve
        from gallery.session import Session

        copy_corpus(self.corpus, self.home, self.fresh)
        tagger = work(self.home)
        if self.settings or self.images:  # in a second copy, so that the first one stays as it is
            tagger.stop()
            copy_corpus(self.home, self.home.with_name("app-other"), fresh=True)
            self.home = self.home.with_name("app-other")
            with contextlib.closing(db.connect(self.home / "gallery.db")) as conn:
                db.set_settings(conn, self.settings)
            tagger = work(self.home)
            if self.images:
                tagger.stop()
                grow(self.home / "gallery.db", self.images)
                tagger = AutoTagger(self.home / "gallery.db", self.home / "models")  # is not started: it would look for the files of the invented images
        self.session = Session(self.home / "gallery.db", tagger)
        self.httpd = serve(self.home / "gallery.db", self.home / "thumbs", "127.0.0.1", 0, self.session)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return self

    def __exit__(self, *_) -> None:
        self.session.tagger.stop()
        self.httpd.shutdown()
        self.httpd.server_close()

    def ask(self, query: str, params: str, offset: int = 0) -> dict:
        for _ in range(600):
            with urllib.request.urlopen(f"{self.url}/api/images?{urllib.parse.urlencode({'q': query, 'limit': DEPTH, 'offset': offset})}&{params}") as r:
                answer = json.load(r)
            if answer.get("without") != "loading":
                return answer
            time.sleep(0.2)  # these are only the results by words: the models are still being loaded
        raise RuntimeError("the models do not load")

    def search(self, query: str) -> list[tuple[int, float]]:
        return listed(self.ask(query, self.params))

    def everything(self, query: str, params: str) -> set[int]:
        """All pages of the list, not only its beginning."""
        out: set[int] = set()
        while items := self.ask(query, params, len(out))["items"]:
            out |= {item["id"] for item in items}
        return out

    def disk(self) -> dict[str, int]:
        return {"index": size(self.home / "gallery.db")}


def work(home: Path):
    """Let the background worker of the app do everything it wants to do, with all folders open."""
    from gallery import db
    from gallery.autotag import AutoTagger

    with contextlib.closing(db.connect(home / "gallery.db")) as conn:
        folders = [r["path"] for r in db.roots(conn)]
    tagger = AutoTagger(home / "gallery.db", home / "models")
    tagger.start()
    tagger.open_folders(folders)
    while tagger.status["state"] not in ("ready", "disabled", "off", "error") or tagger.busy:
        time.sleep(0.1)
    if tagger.status["state"] == "error":
        raise RuntimeError(tagger.status["message"])
    return tagger


def listed(answer: dict) -> list[tuple[int, float]]:
    """The results of the app with a score. When it says how many of the first ones are sure, these have more than 1 and the others less."""
    sure = answer.get("sure")
    return [(item["id"], 1 / n if sure is None else 1 + 1 / n if n <= sure else 1 / (n + 1)) for n, item in enumerate(answer["items"], 1)]


def copy_corpus(corpus: Path, home: Path, fresh: bool = False) -> None:
    """A copy that may be written in, with its own folder for the texts. The photos themselves stay where they are and are only read."""
    from gallery import db

    if fresh and home.is_dir():
        shutil.rmtree(home)
    if (home / "gallery.db").is_file():
        return
    home.mkdir(parents=True, exist_ok=True)
    source, target = sqlite3.connect(f"file:{corpus / 'gallery.db'}?mode=ro", uri=True), sqlite3.connect(home / "gallery.db")
    with contextlib.closing(source), contextlib.closing(target):
        source.backup(target)
    if (corpus / "texts").is_dir():
        shutil.copytree(corpus / "texts", home / "texts", dirs_exist_ok=True)
    if (corpus / "models").exists():
        (home / "models").symlink_to((corpus / "models").resolve())
    with contextlib.closing(db.connect(home / "gallery.db")) as conn:
        db.set_settings(conn, {"texts_dir": str(home / "texts")})


def grow(path: Path, images: int) -> None:
    """Until there are so many images, the same ones again under new numbers and names, with all that the tables with a column image_id
    know about them. One word in ten of a text ends in another letter, so that there are also more different words."""
    from gallery import db, ocr

    def other(text: str, n: int) -> str:
        rng = random.Random(f"{n} {text}")
        return " ".join(w[:-1] + rng.choice("абвгдежзик") if len(w) > 3 and rng.random() < 0.1 else w for w in text.split(" "))

    new = {("images", "path"): "path || ' ' || :n", ("images", "name"): "name || ' ' || :n",
           ("ocr", "text"): "other(text, :n)", ("ocr", "norm"): "normal(other(text, :n))",
           ("text_index", "words"): "''"}  # of docs/search-and-tagging-design.md: these words wait for the app to put them in its index
    with contextlib.closing(db.connect(path)) as conn, conn:
        conn.create_function("other", 2, other)
        conn.create_function("normal", 1, ocr.normalize)
        last, have = conn.execute("SELECT MAX(id), COUNT(*) FROM images").fetchone()
        tables = [("images", "id"), *((t, "image_id") for t, in conn.execute(
            "SELECT m.name FROM sqlite_master m, pragma_table_info(m.name) c WHERE m.type = 'table' AND c.name = 'image_id' ORDER BY m.rowid").fetchall())]
        for n in range(1, math.ceil(images / have)):
            values = {"n": n, "shift": n * last, "last": last, "more": images - n * have}
            for table, key in tables:
                names = [c["name"] for c in conn.execute(f"PRAGMA table_info({table})") if c["name"] not in ("id", key)]
                which = "ORDER BY id LIMIT :more" if table == "images" else "AND image_id + :shift IN (SELECT id FROM images)"
                conn.execute(f"INSERT INTO {table}({', '.join([key, *names])}) SELECT {', '.join([f'{key} + :shift', *(new.get((table, c), c) for c in names)])} "
                             f"FROM {table} WHERE {key} <= :last {which}", values)


# ---------------------------------------------------------------- tagging

FIELDS = ("type", "date", "issuer", "amount")
FEW = 5      # the numbers of a tag with fewer examples say nothing about the tag
FOLDS = 5    # a document is tagged while the tags of its own fold are hidden

Tags = dict[int, dict[str, float]]    # image -> tag -> how sure the method is, 0 to 1
Fields = dict[int, dict[str, str]]    # image -> field -> value


def split_names(text: str) -> set[str]:
    return {name.strip() for name in text.split(";") if name.strip()}


class Labels:
    """The documents of one part, with the tags and the fields that they should have."""

    def __init__(self, folder: Path, part: str = "dev"):
        self.folder, self.part = folder, part
        rows = {int(r["image"]): r for r in read_tsv(folder / "documents.tsv") if r["part"] == part}
        self.tags = {i: split_names(r["tags"]) for i, r in rows.items()}
        self.skip = {i: split_names(r["skip"]) for i, r in rows.items()}
        self.fields = {i: {f: r[f] for f in FIELDS if r[f]} for i, r in rows.items()}
        self.group = {by: {i: r[by] for i, r in rows.items()} for by in ("doc", "topic")}

    @property
    def runs(self) -> Path:
        return self.folder / "tag-runs" / self.part

    def folds(self, by: str = "doc") -> list[set[int]]:
        """All pages of a document (or of a topic) are in one fold. The largest are dealt first, so that the folds are alike."""
        groups = defaultdict(set)
        for i, name in self.group[by].items():
            groups[name].add(i)
        folds: list[set[int]] = [set() for _ in range(FOLDS)]
        for name in sorted(groups, key=lambda n: (-len(groups[n]), n)):
            min(folds, key=len).update(groups[name])
        return folds

    def write_run(self, method: str, tags: Tags, fields: Fields) -> None:
        self.runs.mkdir(parents=True, exist_ok=True)
        write_tsv(self.runs / f"{method}.tsv", ("image", "name", "value", "score"),
                  [(i, "tag", tag, f"{score:.4g}") for i in sorted(tags) for tag, score in sorted(tags[i].items())]
                  + [(i, name, value, "") for i in sorted(fields) for name, value in fields[i].items() if value])

    def read_run(self, method: str) -> tuple[Tags, Fields]:
        tags, fields = defaultdict(dict), defaultdict(dict)
        for r in read_tsv(self.runs / f"{method}.tsv"):
            if r["name"] == "tag":
                tags[int(r["image"])][r["value"]] = float(r["score"])
            else:
                fields[int(r["image"])][r["name"]] = r["value"]
        return dict(tags), dict(fields)


def hand_tags(corpus: Path) -> tuple[dict[int, set[str]], dict[int, set[str]]]:
    """What the user has set and what the user has taken away, on every image."""
    sure, wrong = defaultdict(set), defaultdict(set)
    with contextlib.closing(sqlite3.connect(f"file:{corpus / 'gallery.db'}?mode=ro", uri=True)) as conn:
        for i, name in conn.execute("SELECT it.image_id, t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source = 'manual'"):
            sure[i].add(name)
        for i, name in conn.execute("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id"):
            wrong[i].add(name)
    return dict(sure), dict(wrong)


def tag_counts(labels: Labels, found: dict[int, set[str]]) -> dict[str, list[int]]:
    """tag -> [right, wrong, missed]. Every image of the part counts, also one that got no tags."""
    out = defaultdict(lambda: [0, 0, 0])
    for i, right in labels.tags.items():
        mine = found.get(i, set()) - labels.skip[i]
        for name in mine & right:
            out[name][0] += 1
        for name in mine - right:
            out[name][1] += 1
        for name in right - mine:
            out[name][2] += 1
    return dict(out)


def precision(right: int, wrong: int, missed: int) -> tuple[float, float, float]:
    """Precision, recall and F1. Without a single suggestion there is no precision."""
    p = right / (right + wrong) if right + wrong else float("nan")
    r = right / (right + missed) if right + missed else float("nan")
    return p, r, 2 * right / (2 * right + wrong + missed) if right + wrong + missed else float("nan")


def tag_summary(labels: Labels, found: dict[int, set[str]]) -> dict[str, float]:
    counts = tag_counts(labels, found)
    often = [name for name, (right, _, missed) in counts.items() if right + missed >= FEW]
    p, r, f = precision(*(sum(c[k] for c in counts.values()) for k in range(3)))
    return {"precision": p, "recall": r, "f1": f, "macro": mean(precision(*counts[n])[2] for n in often),
            "macro_p": mean(x for n in often if not math.isnan(x := precision(*counts[n])[0])), "tags": sum(map(len, found.values())) / max(1, len(labels.tags)),
            "none": sum(not found.get(i) for i in labels.tags)}


def same(field: str, right: str, found: str) -> bool:
    """A date may be more exact than the one that was read; an amount is compared as a number;
    an issuer is the same when half of its words are."""
    if field == "date":
        return found.startswith(right)
    if field == "amount":
        return number(right) is not None and number(right) == number(found)
    if field == "issuer":
        a, b = (set(re.findall(r"\w{3,}", x.lower())) for x in (right, found))
        return bool(a and b) and 2 * len(a & b) >= min(len(a), len(b)) and bool(a & b)
    return right.strip().lower() == found.strip().lower()


def number(text: str) -> float | None:
    """1 234,50 лв -> 1234.5"""
    m = re.search(r"\d[\d ]*(?:[.,]\d+)?", text.replace("\u00a0", " "))
    return float(m[0].replace(" ", "").replace(",", ".")) if m else None


def field_summary(labels: Labels, found: Fields) -> dict[str, tuple[int, int, int]]:
    """field -> how many documents have it, for how many something was said, how often it is right"""
    return {f: (sum(f in x for x in labels.fields.values()), sum(bool(found.get(i, {}).get(f)) for i in labels.fields),
                sum(f in x and same(f, x[f], found.get(i, {}).get(f) or "") for i, x in labels.fields.items())) for f in FIELDS}


class AppTags:
    """What the gallery itself suggests for a document that the user has not tagged yet. In a copy the user's tags on it
    are taken away, and the tags that a model once wrote in its .md file, because no new document has these.
    The copy is of the folder where the app has done its work in the background (the one of App), so it has the app's index."""

    def __init__(self, data: Set):
        self.data, self.home = data, data.folder / "work" / "tags"

    def __enter__(self) -> AppTags:
        from gallery import autotag, db
        from gallery.ai import get_model
        from gallery.models import Models

        done = self.data.folder / "work" / "app"
        copy_corpus(self.data.folder / "corpus", done)
        work(done).stop()
        copy_corpus(done, self.home, fresh=True)
        with contextlib.closing(db.connect(self.home / "gallery.db")) as conn:
            looks = conn.execute("SELECT 1 FROM embeddings LIMIT 1").fetchone()
        self.model = get_model(cache_dir=self.home / "models") if looks else None
        self.models = Models(self.home / "models")
        with contextlib.closing(db.connect(self.home / "gallery.db")) as conn:
            autotag.retag(conn, self.model, self.models)  # the names get their vectors once, not in the copy of every fold
        return self

    def __exit__(self, *_) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    @contextlib.contextmanager
    def without(self, images: set[int]):
        """A copy where nobody has said anything about these images yet."""
        from gallery import db

        with contextlib.closing(sqlite3.connect(self.home / "gallery.db")) as source, contextlib.closing(sqlite3.connect(self.home / "fold.db")) as target:
            source.backup(target)
        with contextlib.closing(db.connect(self.home / "fold.db")) as conn:
            with conn:
                conn.executemany("DELETE FROM image_tags WHERE image_id = ?", [(i,) for i in images])
                conn.executemany("DELETE FROM rejected WHERE image_id = ?", [(i,) for i in images])
                conn.executemany("UPDATE ocr SET tags = '', tags_by = '' WHERE image_id = ?", [(i,) for i in images])
            yield conn

    def tag(self, images: set[int], sure: dict[int, set[str]], wrong: dict[int, set[str]]) -> Tags:
        from gallery import autotag

        out: Tags = {}
        with self.without(images) as conn:
            autotag.retag(conn, self.model, self.models)
            for i, name, score in conn.execute("SELECT it.image_id, t.name, it.score FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source != 'folder'"):
                if i in images:
                    out.setdefault(i, {})[name] = 1.0 if score is None else score
        return out


def taggers() -> dict[str, Callable[[Set], object]]:
    """name -> something to be used with `with`, that has tag(images, sure, wrong), and fields(images) if it reads fields"""
    try:
        import tag_trials
    except ImportError as e:
        if e.name != "tag_trials":
            raise
        return {"app": AppTags}
    return {"app": AppTags, **tag_trials.TAGGERS}


def tag_run(tagger, labels: Labels, corpus: Path, by: str) -> tuple[Tags, Fields]:
    """Every document is tagged while the user's tags on it, and on all others of its fold, are hidden."""
    (sure, wrong), out = hand_tags(corpus), {}
    for fold in labels.folds(by):
        seen = lambda tags: {i: names for i, names in tags.items() if i not in fold}
        out.update(tagger.tag(fold, seen(sure), seen(wrong)))
    return out, tagger.fields(set(labels.tags)) if hasattr(tagger, "fields") else {}


def tag_weights(data: Set, labels: Labels) -> tuple[list[tuple[str, float]], Tags]:
    """The weights for gallery/suggest.py, learned on all documents of this part, each with its own tags hidden; and what
    is suggested for every document with weights that were learned on the others."""
    from tag_trials import fit

    from gallery import suggest

    folds, parts = labels.folds("doc"), []
    with AppTags(data) as app:
        for fold in folds:
            with app.without(fold) as conn:
                parts.append(suggest.Numbers(conn, app.models, app.models.look))

    def rows(n: int) -> tuple:
        """The numbers of one fold, and whether each tag is right. The names of screenshots have a rule of their own."""
        numbers, x, y = parts[n], [], []
        for r, i in enumerate(numbers.ids):
            for k, t in enumerate(numbers.names):
                if i in folds[n] and numbers.asked[r, k] and t not in labels.skip[i] and t not in suggest.SHOT_TAGS:
                    x.append(numbers.values[r, k])
                    y.append(t in labels.tags[i])
        return x, y

    import numpy as np

    each, found = [rows(n) for n in range(len(folds))], {}
    learn = lambda without: fit(*(np.array([r for n, part in enumerate(each) if n != without for r in part[k]], float) for k in (0, 1)))
    for n, numbers in enumerate(parts):
        w = learn(n)
        chance = numbers.chances(w[:-1], w[-1])
        for r, i in enumerate(numbers.ids):
            if i in folds[n]:
                found[i] = {t: float(p) for t, p in zip(numbers.names, chance[r]) if p >= 0.4}
    return list(zip((*suggest.SIGNALS, "always"), learn(None).tolist())), found


def tag_tables(labels: Labels, runs: dict[str, tuple[Tags, Fields]], full: bool) -> str:
    share = lambda x: "-" if math.isnan(x) else f"{x:.2f}"
    found = {name: {i: set(t) for i, t in tags.items()} for name, (tags, _) in runs.items()}
    rows = [(name, *(share(s[k]) for k in ("precision", "recall", "f1", "macro_p", "macro")), f"{s['tags']:.1f}", str(s["none"]))
            for name in runs for s in [tag_summary(labels, found[name])]]
    out = [table(("tags", "precision", "recall", "F1", f"precision, tags with {FEW}+", f"F1, tags with {FEW}+", "tags per image", "images without"), rows)]
    if full:
        counts = {name: tag_counts(labels, x) for name, x in found.items()}
        size = {t: sum(t in tags for tags in labels.tags.values()) for tags in labels.tags.values() for t in tags}
        out.append(table(("tag", "documents", *(f"{name}: P / R / F1" for name in runs)),
                         [(t, str(n), *(" / ".join(map(share, precision(*counts[name].get(t, (0, 0, n))))) for name in runs))
                          for t, n in sorted(size.items(), key=lambda x: (-x[1], x[0])) if n >= FEW]))
        for name, (tags, _) in runs.items():
            sure = defaultdict(list)
            for i, mine in tags.items():
                for t, score in mine.items():
                    if i in labels.tags and t not in labels.skip[i]:
                        sure[min(9, int(10 * score))].append((score, t in labels.tags[i]))
            out.append(table((f"how sure {name} is", "tags", "says", "right"),
                             [(f"{k / 10:.1f}+", str(len(v)), *(share(mean(column)) for column in zip(*v))) for k, v in sorted(sure.items(), reverse=True)]))
    if any(fields for _, fields in runs.values()):
        out.append(table(("fields: right / said / in the document", *FIELDS),
                         [(name, *(f"{right} / {said} / {n}" for n, said, right in field_summary(labels, fields).values())) for name, (_, fields) in runs.items() if fields]))
    return "\n\n".join(out)


# ---------------------------------------------------------------- reading of text

def words_on(text: str) -> Counter:
    """Words of three letters and more and numbers of two digits and more, each as many times as it is there."""
    return Counter(re.findall(r"[а-яa-z]{3,}|\d{2,}", text.lower().replace("ѝ", "и")))


def reading(right: str, read: str) -> tuple[float, float, float]:
    """Which part of the words on the page was read, which part of the read words is on the page, and both in one number."""
    page, got = words_on(right), words_on(read)
    both = (page & got).total()
    found, true = both / max(1, page.total()), both / got.total() if got else 1.0  # nothing read has no mistakes
    return found, true, 2 * found * true / (found + true) if both else 0.0


def app_texts(data: Set, images: set[int]) -> dict[int, str]:
    """What the gallery of this folder reads from these images itself: in a copy that has only them and no .md files."""
    from gallery import db, ocr

    home = data.folder / "work" / "reader"
    copy_corpus(data.folder / "corpus", home, fresh=True)
    shutil.rmtree(home / "texts", ignore_errors=True)
    with contextlib.closing(db.connect(home / "gallery.db")) as conn:
        with conn:
            conn.execute(f"DELETE FROM images WHERE id NOT IN ({','.join(map(str, images))})")
            conn.execute("DELETE FROM ocr")
        ocr.request(conn, sorted(images))
        work(home).stop()
        texts = dict(conn.execute("SELECT image_id, text FROM ocr").fetchall())
    shutil.rmtree(home)
    return texts


# ---------------------------------------------------------------- methods

def methods() -> dict[str, Callable[[Set], object]]:
    """name -> something to be used with `with`, that has search(query) -> [(image, score)]"""
    try:
        import search_trials
    except ImportError as e:
        if e.name != "search_trials":
            raise
        return {"app": App}
    return {"app": App, **search_trials.METHODS}


def make_run(searcher, queries: list[dict]) -> tuple[Run, list[float]]:
    run, seconds = {}, []
    for q in queries:
        began = time.perf_counter()
        run[q["id"]] = searcher.search(q["query"])[:DEPTH]
        seconds.append(time.perf_counter() - began)
    return run, seconds


def size(path: Path) -> int:
    """Bytes on the disk; a link counts as what it points to, once."""
    if path.is_file():
        return path.stat().st_size
    return sum({p.resolve(): p.stat().st_size for p in path.rglob("*") if p.is_file()}.values())


def cost(name: str, data: Set, **options) -> dict[str, float]:
    """In a process of its own, so that the memory is of this method only. About 60 searches from the whole list are enough for the times."""
    queries = data.queries[::max(1, len(data.queries) // 60)]
    began = time.perf_counter()
    with methods()[name](data, **(options if name == "app" else {})) as searcher:
        if hasattr(searcher, "forget"):
            searcher.forget()
        ready = time.perf_counter() - began
        make_run(searcher, queries[:5])  # the first searches also load things
        _, seconds = make_run(searcher, queries)
        seconds.sort()
        out = {"start_s": ready, "median_ms": 1000 * statistics.median(seconds), "p95_ms": 1000 * seconds[int(0.95 * len(seconds))]}
        if hasattr(searcher, "index_cost"):
            out.update(searcher.index_cost())
        if hasattr(searcher, "disk"):
            out.update({f"{k}_mb": v / 1e6 for k, v in searcher.disk().items()})
    out["memory_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    return out


# ---------------------------------------------------------------- commands

def _names(args, before: Iterable[str]) -> list[str]:
    """The methods with these names. Without names: the ones that were measured before, or all when there are none."""
    known, before = methods(), set(before)
    if unknown := [n for n in args.methods if n not in known]:
        raise SystemExit(f"unknown methods: {', '.join(unknown)}; there are {', '.join(known)}")
    return args.methods or [n for n in known if n in before] or list(known)


def _stored(name: str, args) -> str:
    """The app asked in another way, or with other settings, is another method: its results do not replace the ones it gives without them."""
    other = "&".join(filter(None, [args.params, *args.set, args.images and f"images={args.images}"]))
    return f"{name}+{other}" if name == "app" and other else name


def _options(name: str, args) -> dict:
    if name == "app":
        return {"fresh": args.fresh, "params": args.params, "settings": dict(pair.split("=", 1) for pair in args.set), "images": args.images}
    if args.set or args.images:
        raise SystemExit("only the app can have other settings or more images")
    return {}


def cmd_run(args, data: Set) -> None:
    for name in _names(args, data.stored()):
        with methods()[name](data, **_options(name, args)) as searcher:
            run, seconds = make_run(searcher, data.queries)
        data.write_run(_stored(name, args), run)
        print(f"{_stored(name, args)}: {len(run)} searches, {1000 * statistics.median(seconds):.0f} ms each", flush=True)


def cmd_score(args, data: Set) -> None:
    queries, grades = data.queries, data.grades
    names = args.methods or data.stored()
    scores = {name: score(data.read_run(name), queries, grades) for name in names}
    print(table(HEAD, [row(name, summary(scores[name], queries)) for name in names]))
    if args.by:
        for value in dict.fromkeys(q[args.by] for q in queries):
            mine = [q for q in queries if q[args.by] == value]
            print(f"\n{args.by}: {value}\n")
            print(table(HEAD, [row(name, summary(scores[name], mine)) for name in names]))
    if args.sure:
        for what, mine in (("documents", [q for q in queries if q["type"] not in LOOKS]), ("photos", [q for q in queries if q["type"] in LOOKS])):
            if mine:
                print(f"\nsearches for {what}\n")
                print(table(SURE_HEAD, [sure_row(name, groups(data.read_run(name), mine, grades)) for name in names]))
    waiting = [q["id"] for q in queries if q["type"] not in NOTHING and not any(grades.get(q["id"], {}).values())]
    if waiting:
        print(f"\nwithout a known answer, not counted: {' '.join(waiting)}")


def cmd_compare(args, data: Set) -> None:
    if len(args.methods) != 2:
        raise SystemExit("give two methods")
    queries, grades = data.queries, data.grades
    a, b = (score(data.read_run(name), queries, grades) for name in args.methods)
    print(table((f"{args.methods[1]} - {args.methods[0]}", "difference", "95% interval", "share <= 0", "better", "worse"), compare(a, b, queries)))


def cmd_pool(args, data: Set) -> None:
    queries = [q for q in data.queries if not args.type or q["type"] in args.type.split(",")]
    work = pool([data.read_run(name) for name in args.methods or data.stored()], queries, data.grades)
    write_pool(args.out, work, queries, data.notes)
    print(f"{sum(map(len, work.values()))} results of {len(work)} searches in {args.out}")
    if args.sheets:
        print(sheets(args.sheets, work, data.folder / "corpus", lambda i: args.all_kinds or i["kind"] == "photo"), "contact sheets")


def cmd_judge(args, data: Set) -> None:
    work, marks = (Path(p).read_text("utf-8") for p in args.methods)
    added, odd = judge(data.folder, work, marks)
    print("\n".join([*odd, f"{added} grades"]))


def cmd_cost(args, data: Set) -> None:
    for name in _names(args, (p.stem for p in (data.folder / "costs").glob("*.json"))):
        _options(name, args)  # says at once when they cannot be used
        out = subprocess.run([sys.executable, __file__, "--data", str(data.folder), "--params", args.params, "--images", str(args.images),
                              *(word for pair in args.set for word in ("--set", pair)), "_cost", name], stdout=subprocess.PIPE, check=True, text=True)
        found, name = json.loads(out.stdout.splitlines()[-1]), _stored(name, args)
        path = data.folder / "costs" / f"{name}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(found, indent=1) + "\n", "utf-8")
        print(name, json.dumps({k: round(v, 1) for k, v in found.items()}), flush=True)


def cmd_tags(args, data: Set) -> None:
    """A name that is no method may be a run stored before, for example the app as it was."""
    labels, known, runs = Labels(data.folder, data.part), taggers(), {}
    for name in args.methods or known:
        stored = name if args.hide == "doc" else f"{name}-{args.hide}"
        there = (labels.runs / f"{stored}.tsv").is_file()
        if name not in known and not there:
            raise SystemExit(f"unknown method: {name}; there are {', '.join(known)}")
        if name in known and (args.fresh or not there):
            with known[name](data) as tagger:
                labels.write_run(stored, *tag_run(tagger, labels, data.folder / "corpus", args.hide))
        runs[name] = labels.read_run(stored)
    print(tag_tables(labels, runs, full=len(runs) <= 3))


def cmd_weights(args, data: Set) -> None:
    """Also stores the run app-cv: how good the app is on documents that its weights have not seen."""
    labels = Labels(data.folder, data.part)
    weights, found = tag_weights(data, labels)
    print(table(("signal", "weight"), [(name, f"{w:.3f}") for name, w in weights]))
    labels.write_run("app-cv", found, {})
    print("\n" + tag_tables(labels, {"app-cv": (found, {})}, full=True))


def cmd_reader(args, data: Set) -> None:
    """Without names: the gallery and every reader that has read all the pages before."""
    pages = {int(r["image"]): r["how"] for r in read_tsv(data.folder / "pages.tsv") if r["part"] == data.part}
    with contextlib.closing(sqlite3.connect(f"file:{data.folder / 'corpus' / 'gallery.db'}?mode=ro", uri=True)) as conn:
        right = dict(conn.execute("SELECT image_id, text FROM ocr WHERE file_mtime IS NOT NULL").fetchall())
    rows, before = [], (f for f in (data.folder / "cache" / "ocr").glob("*") if all((f / f"{i}.txt").is_file() for i in pages))
    for name in args.methods or ["app", *sorted(f.name for f in before if f.name != "app")]:
        files = {i: data.folder / "cache" / "ocr" / name / f"{i}.txt" for i in pages}
        if name == "app" and (args.fresh or not all(f.is_file() for f in files.values())):
            texts = app_texts(data, set(pages))
            for i, f in files.items():
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(texts.get(i, ""), "utf-8")
        if unread := [str(i) for i, f in files.items() if not f.is_file()]:
            raise SystemExit(f"{name} has not read {len(unread)} of the {len(pages)} pages: {' '.join(unread[:20])}")
        cells = []
        for how in ("print", "hand"):
            got = [reading(right[i], files[i].read_text("utf-8")) for i in pages if pages[i] == how]
            cells += [str(len(got)), *(f"{mean(g[k] for g in got):.3f}" for k in range(3)), str(sum(g[0] < 0.5 for g in got))]
        rows.append((name, *cells))
    head = ("pages", "words found", "of them right", "F1", "under half")
    print(table(("reader", *(f"{x}, {how}" for how in ("printed", "by hand") for x in head)), rows))


def cmd_lost(args, data: Set) -> None:
    """Over the searches of this part and the names of all tags."""
    if len(args.methods) != 2:
        raise SystemExit("say two ways to ask the app, for example: lost mode=exact mode=meaning")
    first, second = args.methods
    with App(data, **_options("app", args)) as app:
        with contextlib.closing(sqlite3.connect(f"file:{data.folder / 'corpus' / 'gallery.db'}?mode=ro", uri=True)) as conn:
            asked = dict.fromkeys([q["query"] for q in data.queries] + [name for name, in conn.execute("SELECT name FROM tags ORDER BY name")])
        found = {q: app.everything(q, first) for q in asked}
        lost = {q: ids for q in asked if (ids := found[q] - app.everything(q, second))}
    for q, ids in lost.items():
        print(f"{q}: {len(ids)} of {len(found[q])}: {' '.join(map(str, sorted(ids)[:20]))}")
    print(f"{len(asked)} searches, {sum(map(len, found.values()))} results with {first}, {sum(map(len, lost.values()))} of them are not there with {second}")


def cmd_all(args, data: Set) -> None:
    cmd_run(args, data)
    cmd_score(args, data)
    names, args.methods = args.methods, []  # these are ways of searching
    if (data.folder / "documents.tsv").is_file():
        cmd_tags(args, data)
    if (data.folder / "pages.tsv").is_file():
        cmd_reader(args, data)
    args.methods = names
    if data.part != "held":
        cmd_cost(args, data)


COMMANDS = {"all": cmd_all, "run": cmd_run, "score": cmd_score, "compare": cmd_compare, "pool": cmd_pool, "judge": cmd_judge, "cost": cmd_cost, "tags": cmd_tags, "weights": cmd_weights, "reader": cmd_reader, "lost": cmd_lost,
            "_cost": lambda args, data: print(json.dumps(cost(args.methods[0], data, **_options(args.methods[0], args))))}


def main(argv: list[str] | None = None) -> int:
    from gallery.__main__ import DEFAULT_DATA

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=COMMANDS)
    p.add_argument("methods", nargs="*", help="names of methods; without names run and cost repeat what was measured before (all methods when nothing was), "
                   "score and pool take all stored runs; for judge: the pool and the marks; for lost: two ways to ask")
    p.add_argument("--data", type=Path, default=DEFAULT_DATA / "search-eval")
    p.add_argument("--part", choices=("dev", "held"), default="dev")
    p.add_argument("--by", choices=("type", "lang"), help="score: also a table for every type or language")
    p.add_argument("--sure", action="store_true", help="score: also how good the sure results are, for methods that say which these are")
    p.add_argument("--fresh", action="store_true", help="run app, lost: start again from the frozen corpus; tags, reader: do not use the stored results")
    p.add_argument("--hide", choices=("doc", "topic"), default="doc", help="tags: hide the user's tags of the same document, or of its whole topic")
    p.add_argument("--params", default="", help="run, cost app: more parameters for /api/images, for example sort=name; stored as app+sort=name")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="run, cost app: a setting of the gallery, only for this time; stored as app+KEY=VALUE")
    p.add_argument("--images", type=int, default=0, help="cost app: with the same images again and again until there are so many; stored as app+images=10000")
    p.add_argument("--out", type=Path, default=Path("pool.txt"), help="pool: where the work list goes")
    p.add_argument("--type", help="pool: only these types of searches, with commas")
    p.add_argument("--sheets", type=Path, help="pool: a folder for contact sheets of the photos")
    p.add_argument("--all-kinds", action="store_true", help="pool: documents on the sheets too")
    args = p.parse_args(argv)
    data = Set(args.data, args.part)
    if args.part == "held":
        data.note_held(" ".join(argv or sys.argv[1:]))
    COMMANDS[args.command](args, data)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    sys.exit(main())
