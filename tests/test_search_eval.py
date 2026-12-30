"""Tests for the script that measures searching and tagging, with invented data."""

import contextlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import search_eval as ev  # noqa: E402

from gallery import db, ocr  # noqa: E402


def query(id, type="exact", need=None, text="куче", part="dev", lang="bg"):
    return {"id": id, "part": part, "type": type, "lang": lang, "need": need or id, "query": text}


class MeasureTest(unittest.TestCase):
    def test_perfect_order(self):
        found = ev.measure([1, 2, 3], {1: 2, 2: 1, 3: 0})
        self.assertEqual([found[k] for k in ("recall", "ndcg", "mrr")], [1, 1, 1])
        self.assertAlmostEqual(found["precision"], 2 / 3)

    def test_order_matters_for_ndcg_and_mrr_but_not_for_recall(self):
        found = ev.measure([9, 1], {1: 2, 9: 0})
        self.assertEqual((found["recall"], found["mrr"]), (1, 0.5))
        self.assertAlmostEqual(found["ndcg"], 1 / math.log2(3))

    def test_exact_answer_before_acceptable_one(self):
        grades = {1: 2, 2: 1}
        self.assertGreater(ev.measure([1, 2], grades)["ndcg"], ev.measure([2, 1], grades)["ndcg"])

    def test_recall_can_reach_1_with_more_good_images_than_places(self):
        grades = {i: 1 for i in range(60)}
        self.assertEqual(ev.measure(list(range(10)), grades)["recall"], 1)

    def test_answer_below_the_first_ten_counts_only_for_mrr(self):
        found = ev.measure([*range(100, 110), 1], {1: 2})
        self.assertEqual((found["recall"], found["ndcg"]), (0, 0))
        self.assertAlmostEqual(found["mrr"], 1 / 11)

    def test_nothing_found(self):
        found = ev.measure([], {1: 2})
        self.assertEqual([found[k] for k in ("recall", "ndcg", "mrr", "precision", "shown")], [0, 0, 0, 0, 0])

    def test_unjudged_results_are_seen(self):
        self.assertEqual(ev.measure([1, 2, 3, 4], {1: 2, 2: 0})["judged"], 0.5)


class ScoreTest(unittest.TestCase):
    queries = [query("a"), query("b"), query("n", "none"), query("m", "none"), query("w")]
    grades = {"a": {1: 2}, "b": {2: 1, 3: 0}, "n": {5: 0}}

    def test_no_answer_searches_count_what_is_shown(self):
        got = ev.score({"a": [(1, 1.0)], "n": [(5, 0.1), (6, 0.1)]}, self.queries, self.grades)
        self.assertEqual(got["n"], {"false": 2, "any": 1})
        self.assertEqual(got["m"], {"false": 0, "any": 0})
        self.assertNotIn("w", got)  # nobody knows its answer
        whole = ev.summary(got, self.queries)
        self.assertEqual((whole["n"], whole["n_none"]), (2, 2))
        self.assertEqual((whole["recall"], whole["any"], whole["false"]), (0.5, 0.5, 1))

    def test_table_has_a_row_for_each_method(self):
        text = ev.table(ev.HEAD, [ev.row("empty", ev.summary({}, self.queries))])
        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn("| empty", text)

    def test_compare_counts_better_and_worse(self):
        good, bad = {"a": [(1, 1.0)], "b": [(2, 1.0)]}, {"a": [(9, 1.0), (1, 0.5)]}
        a, b = (ev.score(run, self.queries, self.grades) for run in (bad, good))
        rows = {r[0]: r for r in ev.compare(a, b, self.queries)}
        self.assertEqual(rows["recall"][1], "+0.500")
        self.assertEqual(rows["mrr"][4:], ["2", "0"])
        self.assertEqual(rows["mrr"][3], "0.000")
        only = {r[0]: r for r in ev.compare(a, b, self.queries[1:])}  # the difference and its interval are over the same searches
        self.assertEqual(["+1.000", "+1.000 .. +1.000"], only["recall"][1:3])

    def test_same_need_is_drawn_together(self):
        needs = ev.by_need([query("a", need="x"), query("b", need="x"), query("c")])
        self.assertEqual(needs, {"x": ["a", "b"], "c": ["c"]})
        drawn = []
        ev.resample(needs, lambda ids: drawn.append(ids) or 1.0, times=20)
        self.assertTrue(all(ids.count("a") == ids.count("b") for ids in drawn))


class SureTest(unittest.TestCase):
    def test_a_list_that_says_what_is_sure(self):
        queries = [query("q1"), query("q2"), query("q3", "none"), query("q4", "none")]
        run = {"q1": [(1, 1.4), (2, 1.0), (3, 0.8)], "q2": [(5, 0.9)], "q3": [(7, 1.1), (8, 0.5)], "q4": []}
        found = ev.groups(run, queries, {"q1": {1: 2, 2: 0, 3: 1}, "q2": {5: 2}, "q3": {7: 0}})
        self.assertEqual({"right": 0.5, "found": 0.5, "sure": 1.0, "near": 1.0, "wrong": 0.5, "shown": 1.0}, found)

    def test_the_answer_of_the_app(self):
        items = [{"id": 7}, {"id": 5}, {"id": 9}]
        self.assertEqual([(7, 1.0), (5, 0.5), (9, 1 / 3)], ev.listed({"items": items}))  # it does not say what is sure
        self.assertEqual([True, True, False], [s >= 1 for _, s in ev.listed({"items": items, "sure": 2})])
        self.assertEqual([False, False, False], [s >= 1 for _, s in ev.listed({"items": items, "sure": 0})])


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.queries = [query("a"), query("b")]

    def work(self, runs, grades=None):
        ev.write_pool(self.folder / "work.txt", ev.pool(runs, self.queries, grades or {}), self.queries, {1: "бележка"})
        return (self.folder / "work.txt").read_text("utf-8")

    def test_pool_does_not_tell_the_method_or_the_place(self):
        first, second = {"a": [(1, 9.0), (2, 8.0)]}, {"a": [(3, 0.5), (1, 0.4)]}
        self.assertEqual(self.work([first, second]), self.work([second, first]))
        self.assertEqual(sorted(ev.pool([first, second], self.queries, {})["a"]), [1, 2, 3])

    def test_pool_has_only_the_first_ten_and_nothing_judged(self):
        run = {"a": [(i, 1.0) for i in range(1, 21)]}
        self.assertEqual(sorted(ev.pool([run], self.queries, {"a": {3: 0}})["a"]), [1, 2, 4, 5, 6, 7, 8, 9, 10])

    def test_marks(self):
        self.assertEqual(ev.read_marks("a 2: 5 6 1: 7  # comment\n\nb\n"), {"a": {5: 2, 6: 2, 7: 1}, "b": {}})
        for bad in ("a 5", "a 3: 5"):
            with self.assertRaises(ValueError):
                ev.read_marks(bad)

    def test_unmarked_results_of_a_marked_search_are_bad(self):
        work = self.work([{"a": [(1, 1.0), (2, 1.0)], "b": [(4, 1.0)]}])
        added, odd = ev.judge(self.folder, work, "a 2: 1")
        self.assertEqual(ev.Set(self.folder).grades, {"a": {1: 2, 2: 0}})
        self.assertEqual((added, odd), (2, ["b: in the pool, but not marked"]))

    def test_old_grade_stays(self):
        work = self.work([{"a": [(1, 1.0)]}])
        ev.judge(self.folder, work, "a 2: 1")
        _, odd = ev.judge(self.folder, work, "a 1: 1")
        self.assertEqual(ev.Set(self.folder).grades["a"], {1: 2})
        self.assertIn("a: 1 has 2 already, not 1", odd)

    def test_run_is_stored_and_read(self):
        data = ev.Set(self.folder)
        data.write_run("words", {"a": [(7, 0.5), (8, 0.25)], "b": []})
        self.assertEqual(data.read_run("words"), {"a": [(7, 0.5), (8, 0.25)]})
        self.assertEqual(data.stored(), ["words"])


class LabelsTest(unittest.TestCase):
    """Tagging: what is right, what is wrong, and what must not be counted."""

    head = ("image", "part", "topic", "doc", "type", "date", "issuer", "amount", "tags", "skip")

    def labels(self, *rows, part="dev"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ev.write_tsv(Path(tmp.name) / "documents.tsv", self.head, rows)
        return ev.Labels(Path(tmp.name), part)

    def document(self, image, tags="", skip="", doc=None, topic="t", part="dev", date="", issuer="", amount="", type="писмо"):
        return image, part, topic, doc or f"d{image}", type, date, issuer, amount, tags, skip

    def test_counts(self):
        labels = self.labels(self.document(1, "ток; град"), self.document(2, "ток", skip="спомен"), self.document(3))
        counts = ev.tag_counts(labels, {1: {"ток"}, 2: {"град", "спомен"}})
        self.assertEqual(counts, {"ток": [1, 0, 1], "град": [0, 1, 1]})  # the skipped tag is neither right nor wrong

    def test_summary(self):
        labels = self.labels(*(self.document(i, "ток") for i in range(4)), self.document(4, "ток; рядко"))
        got = ev.tag_summary(labels, {0: {"ток"}, 1: {"ток"}, 2: {"друго"}})
        self.assertAlmostEqual(got["precision"], 2 / 3)
        self.assertAlmostEqual(got["recall"], 2 / 6)
        self.assertAlmostEqual(got["macro"], 4 / 7)  # only the tag with five examples: 2 of 5, nothing wrong
        self.assertEqual(got["none"], 2)

    def test_a_tag_that_is_never_suggested_has_no_precision(self):
        self.assertTrue(math.isnan(ev.precision(0, 0, 5)[0]))
        self.assertEqual(ev.precision(0, 0, 5)[1:], (0, 0))

    def test_pages_of_one_document_are_in_one_fold(self):
        labels = self.labels(*(self.document(i, doc=f"d{i // 3}", topic=f"t{i // 9}") for i in range(60)))
        for by, pages in (("doc", 3), ("topic", 9)):
            folds = labels.folds(by)
            self.assertEqual(sorted(i for fold in folds for i in fold), list(range(60)))
            for fold in folds:
                self.assertTrue(all({j for j in range(60) if j // pages == i // pages} <= fold for i in fold))

    def test_fields(self):
        self.assertTrue(ev.same("date", "2024-05", "2024-05-17"))
        self.assertFalse(ev.same("date", "2024-05-17", "2024-05"))
        self.assertTrue(ev.same("amount", "1 234,50 лв", "1234.5"))
        self.assertFalse(ev.same("amount", "1 234,50 лв", "без сума"))
        self.assertTrue(ev.same("issuer", "Община Примерово", "ОБЩИНА ПРИМЕРОВО, отдел Приходи"))
        self.assertFalse(ev.same("issuer", "Община Примерово", ""))
        labels = self.labels(self.document(1, date="2024-05-17", amount="12 лв"), self.document(2, date="2023-01-01"), self.document(3))
        got = ev.field_summary(labels, {1: {"date": "2024-05-17", "amount": "13"}, 3: {"date": "2020-01-01"}})
        self.assertEqual((got["date"], got["amount"]), ((2, 2, 1), (1, 1, 0)))

    def test_run_is_stored_and_read(self):
        labels = self.labels(self.document(1), self.document(2, part="held"))
        self.assertEqual(list(labels.tags), [1])
        labels.write_run("x", {1: {"ток": 0.5}}, {1: {"date": "2024", "issuer": ""}})
        self.assertEqual(labels.read_run("x"), ({1: {"ток": 0.5}}, {1: {"date": "2024"}}))

    def test_own_tags_are_hidden(self):
        """The tagger must never see what the user has put on the document that it tags, nor on the other pages of it."""
        labels = self.labels(*(self.document(i, "ток", doc=f"d{i // 2}") for i in range(12)))
        seen = []

        class Spy:
            def tag(self, images, sure, wrong):
                seen.append((images, set(sure) | set(wrong)))
                return {i: {"ток": 1.0} for i in images}

        with mock.patch.object(ev, "hand_tags", return_value=({i: {"ток"} for i in range(12)}, {3: {"град"}})):
            tags, fields = ev.tag_run(Spy(), labels, Path(), "doc")
        self.assertEqual((set(tags), fields), (set(range(12)), {}))
        for images, known in seen:
            self.assertFalse(images & known)
            self.assertEqual(images | known, set(range(12)))


class ReadingTest(unittest.TestCase):
    def test_words_and_numbers_are_counted(self):
        found, right, both = ev.reading("Фактура за ток, 12,50 лв. от 2024", "фактура ток 2024 грешка")  # "за", "лв" and "от" are too short
        self.assertAlmostEqual(found, 3 / 5)
        self.assertAlmostEqual(right, 3 / 4)
        self.assertAlmostEqual(both, 2 / 3)

    def test_a_word_counts_as_often_as_it_is_there(self):
        self.assertEqual(ev.reading("ток ток ток", "ток")[:2], (1 / 3, 1))
        self.assertEqual(ev.reading("ток", "ток ток")[:2], (1, 1 / 2))

    def test_nothing_read(self):
        self.assertEqual(ev.reading("ток", ""), (0, 1, 0))


class AppTest(unittest.TestCase):
    """The gallery itself, over an invented corpus and without a model."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder, photos = Path(self.tmp.name) / "set", Path(self.tmp.name) / "photos"
        photos.mkdir()
        (self.folder / "corpus").mkdir(parents=True)
        for name in ("a.jpg", "b.jpg"):
            Image.new("RGB", (40, 30), "white").save(photos / name)
        conn = db.connect(self.folder / "corpus" / "gallery.db")
        db.add_root(conn, str(photos))
        db.scan_root(conn, str(photos))
        db.set_settings(conn, {"auto_enabled": "0", "ocr_enabled": "0"})
        self.ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM images")}
        with conn:
            conn.executemany("INSERT INTO ocr(image_id, mtime, text, norm) SELECT id, mtime, ?, ? FROM images WHERE id = ?",
                             [(text, ocr.normalize(text), self.ids[name]) for name, text in
                              (("a.jpg", "Фактура за ремонт на велосипед"), ("b.jpg", "Покана за концерт"))])
        conn.close()
        ev.write_tsv(self.folder / "queries.tsv", ("id", "part", "type", "lang", "need", "query"),
                     [query("q1", text="велосипеди").values(), query("q2", "none", text="подводница").values(),
                      query("q3", text="концерт", part="held").values()])
        ev.write_tsv(self.folder / "judgements.tsv", ("query", "image", "grade"), [("q1", self.ids["a.jpg"], 2)])

    def call(self, *words):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ev.main([*words, "--data", str(self.folder)])
        return out.getvalue()

    def test_run_and_score(self):
        before = (self.folder / "corpus" / "gallery.db").read_bytes()
        self.call("run", "app")
        self.assertEqual((self.folder / "corpus" / "gallery.db").read_bytes(), before)  # only the copy is written in
        self.assertEqual(ev.Set(self.folder).read_run("app"), {"q1": [(self.ids["a.jpg"], 1.0)]})
        line = next(x for x in self.call("score").splitlines() if x.startswith("| app"))
        self.assertEqual([x.strip() for x in line.split("|")[2:6]], ["1", "1.000", "1.000", "1.000"])
        self.assertFalse((self.folder / "held.log").exists())

    def test_the_app_asked_in_another_way_is_kept_apart(self):
        self.call("run", "app", "--params", "sort=name")
        self.assertEqual(ev.Set(self.folder).stored(), ["app+sort=name"])
        self.assertIn("app+sort=name", self.call("score", "--sure"))

    def test_what_another_way_to_ask_loses(self):
        """All pages of the list are compared, not only what fits on the first one."""
        self.assertIn("2 searches, 1 results with sort=name, 0 of them are not there with sort=taken", self.call("lost", "sort=name", "sort=taken"))
        with mock.patch.object(ev, "DEPTH", 1), contextlib.closing(db.connect(self.folder / "corpus" / "gallery.db")) as conn, conn:
            db.add_tags(conn, list(self.ids.values()), ["велосипеди"])
            conn.commit()
            said = self.call("lost", "sort=name", "kind=other", "--fresh")
        self.assertIn("велосипеди: 2 of 2: " + " ".join(map(str, sorted(self.ids.values()))), said)
        self.assertIn("2 searches, 2 results with sort=name, 2 of them are not there with kind=other", said)

    def test_a_setting_for_one_time(self):
        self.call("run", "app", "--set", "folder_enabled=0", "--params", "sort=name")
        self.assertEqual(ev.Set(self.folder).stored(), ["app+sort=name&folder_enabled=0"])
        for copy, value in (("app", "1"), ("app-other", "0")):
            with contextlib.closing(db.connect(self.folder / "work" / copy / "gallery.db")) as conn:
                self.assertEqual(value, db.get_settings(conn)["folder_enabled"])
        with self.assertRaises(SystemExit):
            self.call("run", "words", "--set", "folder_enabled=0")

    def test_without_names_what_was_measured_before_is_repeated(self):
        self.call("run", "app")
        self.assertEqual(["app: 2 searches"], [line.split(",")[0] for line in self.call("run").splitlines()])

    def test_a_larger_gallery_of_the_same_images(self):
        path = Path(self.tmp.name) / "grown.db"
        path.write_bytes((self.folder / "corpus" / "gallery.db").read_bytes())
        with contextlib.closing(db.connect(path)) as conn, conn:
            db.add_tags(conn, [self.ids["a.jpg"]], ["ремонт"])
            conn.execute("UPDATE ocr SET text = ?", ("Фактура за ремонт на велосипед. " * 20,))
        ev.grow(path, 7)
        with contextlib.closing(db.connect(path)) as conn:
            self.assertEqual(7, conn.execute("SELECT COUNT(DISTINCT path) FROM images").fetchone()[0])
            texts = conn.execute("SELECT text, norm FROM ocr JOIN images ON id = image_id WHERE name LIKE 'a.jpg%' ORDER BY id").fetchall()
            self.assertEqual([4, 4], [len(texts), db.search(conn, 'таг:"ремонт"')["total"]])
            self.assertTrue(all(ocr.normalize(text) == norm for text, norm in texts[1:]))
            self.assertEqual(4, len({text for text, _ in texts}))
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_cost_of_the_app_with_more_images(self):
        self.call("cost", "app", "--images", "20")
        found = json.loads((self.folder / "costs" / "app+images=20.json").read_text("utf-8"))
        self.assertGreater(found["median_ms"], 0)
        with self.assertRaises(SystemExit):
            self.call("cost", "words", "--images", "20")

    def test_every_use_of_the_held_out_part_is_written_down(self):
        self.call("run", "app", "--part", "held")
        self.assertEqual(ev.Set(self.folder, "held").read_run("app"), {"q3": [(self.ids["b.jpg"], 1.0)]})
        self.assertEqual(ev.Set(self.folder).stored(), [])
        self.assertIn("run app --part held", (self.folder / "held.log").read_text("utf-8"))

    def test_tags_of_the_gallery(self):
        """Three tagged bills teach the tag, and the fourth gets it. Its own tags and those once written by a model are hidden."""
        photos = Path(self.tmp.name) / "photos"
        for name in ("bill0", "bill1", "bill2", "bill3", "letter"):
            Image.new("RGB", (40, 30), "white").save(photos / f"{name}.jpg")
        conn = db.connect(self.folder / "corpus" / "gallery.db")
        db.scan_root(conn, str(photos))
        bills = [r["id"] for r in conn.execute("SELECT id FROM images WHERE name LIKE 'bill%' ORDER BY id")]
        with conn:
            text = "Сметка за ток, клиентски номер, дневна и нощна енергия, мрежови услуги, акциз, данъчна основа, обща сума за плащане"
            conn.executemany("INSERT INTO ocr(image_id, mtime, text, norm, tags, tags_by) SELECT id, mtime, ?, ?, 'стар', 'модел' FROM images WHERE id = ?",
                             [(text, ocr.normalize(text), i) for i in bills])
            letter = "Уважаеми съседи, каним ви на среща в събота от десет часа пред входа, за да изберем цвят за новата боя на стълбището"
            conn.execute("INSERT INTO ocr(image_id, mtime, text, norm) SELECT id, mtime, ?, ? FROM images WHERE name = 'letter.jpg'", (letter, ocr.normalize(letter)))
        for i in bills:
            db.add_tags(conn, [i], ["ток"])
        conn.close()
        ev.write_tsv(self.folder / "documents.tsv", LabelsTest.head,
                     [(i, "dev", "t", f"d{i}", "сметка", "", "", "", "ток", "") for i in bills] + [(self.ids["b.jpg"], "dev", "t", "d", "покана", "", "", "", "", "")])
        before = (self.folder / "corpus" / "gallery.db").read_bytes()
        shown = self.call("tags", "app")
        self.assertEqual((self.folder / "corpus" / "gallery.db").read_bytes(), before)
        self.assertEqual({i: set(t) for i, t in ev.Labels(self.folder).read_run("app")[0].items()}, {i: {"ток"} for i in bills})
        self.assertIn("| app  |      1.00 |   1.00 | 1.00 |", shown)
        ev.Labels(self.folder).write_run("before", {}, {})  # a stored run, for example of the app as it was
        shown = self.call("tags", "before", "app")
        self.assertIn("| before |         - |   0.00 | 0.00 |", shown)
        self.assertIn("| app    |      1.00 |   1.00 | 1.00 |", shown)
        with self.assertRaises(SystemExit):
            self.call("tags", "nobody")
        # what the app has made in its own copy counts too, here a text that it has read later
        with contextlib.closing(db.connect(self.folder / "work" / "app" / "gallery.db")) as conn, conn:
            conn.execute("UPDATE ocr SET text = ?, norm = ? WHERE image_id = ?", (text, ocr.normalize(text), self.ids["b.jpg"]))
        self.call("tags", "app", "--fresh")
        self.assertEqual(ev.Labels(self.folder).read_run("app")[0][self.ids["b.jpg"]].keys(), {"ток"})

    def test_what_the_gallery_reads(self):
        """Its reader is asked for the pages again, although they have a checked text, and the checked text stays."""
        with contextlib.closing(db.connect(self.folder / "corpus" / "gallery.db")) as conn, conn:
            conn.execute("UPDATE ocr SET file_mtime = 1")
        ev.write_tsv(self.folder / "pages.tsv", ("image", "part", "how"), [(self.ids["a.jpg"], "dev", "print"), (self.ids["b.jpg"], "held", "hand")])
        before = (self.folder / "corpus" / "gallery.db").read_bytes()
        with mock.patch.object(ocr, "read_text", return_value="Фактура за ремонт на кола") as read, mock.patch.object(ocr, "available", return_value=(True, "")):
            shown = self.call("reader")
        self.assertEqual([Path(c.args[0]).name for c in read.call_args_list], ["a.jpg"])  # not the page of the other part
        self.assertEqual([x.strip() for x in shown.splitlines()[2].split("|")[1:7]], ["app", "1", "0.667", "0.667", "0.667", "0"])
        self.assertEqual((self.folder / "corpus" / "gallery.db").read_bytes(), before)
        self.assertEqual(self.call("reader", "app"), shown)  # from the stored texts
        with self.assertRaises(SystemExit):
            self.call("reader", "another")

    def test_one_command_repeats_everything(self):
        with contextlib.closing(db.connect(self.folder / "corpus" / "gallery.db")) as conn, conn:
            conn.execute("UPDATE ocr SET file_mtime = 1")
        ev.write_tsv(self.folder / "documents.tsv", LabelsTest.head, [(self.ids["a.jpg"], "dev", "t", "d", "фактура", "", "", "", "ремонт", "")])
        ev.write_tsv(self.folder / "pages.tsv", ("image", "part", "how"), [(self.ids["a.jpg"], "dev", "print")])
        for reader, text in (("app", "Фактура"), ("another", "Фактура за ремонт на велосипед")):
            (self.folder / "cache" / "ocr" / reader).mkdir(parents=True)
            (self.folder / "cache" / "ocr" / reader / f"{self.ids['a.jpg']}.txt").write_text(text, "utf-8")
        self.call("run", "app")
        ev.Labels(self.folder).write_run("app", {}, {})
        (self.folder / "costs").mkdir()
        (self.folder / "costs" / "app.json").write_text("{}", "utf-8")  # measured before, so it is measured again
        with mock.patch.object(ev, "taggers", return_value={"app": None}):
            shown = self.call("all")
        for row in ("| app    | 1 |", "| app  |         - |   0.00 |", "| app     |              1 |                0.333 |", "| another |              1 |                1.000 |"):
            self.assertIn(row, shown)  # searches, tags, readers
        self.assertGreater(json.loads((self.folder / "costs" / "app.json").read_text("utf-8"))["memory_mb"], 1)

    def test_contact_sheets(self):
        made = ev.sheets(self.folder / "sheets", {"q1": list(self.ids.values())}, self.folder / "corpus", lambda i: True)
        self.assertEqual(made, 1)
        self.assertTrue((self.folder / "sheets" / "q1.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
