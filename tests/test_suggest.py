"""Tags for documents: the numbers, the chance, what the page gets, and the whole path of a new document. Invented data and stand-ins for the models."""

import re
import socket
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from test_meaning import Meaning, wait_for
from test_ranker import ApiTest

import fake_models
from gallery import autotag, db, meaning, models, ocr, suggest, vocabulary

LOOK = "google/siglip2-base-patch16-224"


class LearnedTest(unittest.TestCase):
    def test_an_example_is_looked_at_as_if_it_had_no_tag(self):
        """The short way gives what learning again without it would give."""
        rng = np.random.default_rng(1)
        x = rng.normal(size=(12, 5))
        known, has = np.array([0, 2, 3, 5, 7, 8]), rng.integers(0, 2, (6, 3)).astype(float)
        said = suggest.learned(x @ x.T, known, has)
        for n, row in enumerate(known):
            others = np.delete(np.arange(6), n)
            again = suggest.learned(x @ x.T, known[others], has[others])
            np.testing.assert_allclose(said[row], again[row], atol=1e-8)

    def test_one_example_is_enough_and_none_says_nothing(self):
        x = np.eye(3)[[0, 1, 0, 1]] + 0.01
        said = suggest.learned(x @ x.T, np.array([0, 1]), np.array([[1.0], [0.0]]))
        self.assertGreater(said[2, 0], 0.7)
        self.assertLess(said[3, 0], 0.3)
        self.assertFalse(suggest.learned(x @ x.T, np.array([0]), np.array([[1.0]])).any())

    def test_a_few_examples_that_are_all_the_same_do_not_speak_for_everything(self):
        x = np.eye(4)[[0, 0, 1, 2, 0]] + 0.01
        said = suggest.learned(x @ x.T, np.array([0, 1]), np.array([[1.0], [1.0]]))
        self.assertGreater(said[4, 0], 0.6)  # is like them
        self.assertLess(said[2:4, 0].max(), 0.4)  # and these are not


class Documents(Meaning):
    """The sample of test_ranker.py, with the vectors ready."""

    def setUp(self):
        super().setUp()
        self.embed()

    def numbers(self):
        return suggest.Numbers(self.conn, self.models, LOOK)

    def value(self, numbers, name, tag, signal):
        return float(numbers.values[numbers.ids.index(self.id[name]), numbers.names.index(tag), suggest.SIGNALS.index(signal)])

    def add(self, name, text, n=50, kind="document", tags=()):
        self.picture(name, n)
        db.scan_root(self.conn, self.root)
        self.id[name] = self.conn.execute("SELECT id FROM images WHERE path = ?", (str(self.pics / name),)).fetchone()[0]
        with self.conn:
            self.conn.execute("UPDATE images SET kind = ?, kind_by = 'auto' WHERE id = ?", (kind, self.id[name]))
        if text:
            self.write(name, text)
        db.add_tags(self.conn, [self.id[name]], list(tags))
        self.embed()
        return self.id[name]

    def retag(self):
        look = meaning.LookTexts(self.conn, LOOK, lambda: self.models.use("look"))
        return autotag.retag(self.conn, look, self.models)

    def of(self, name):
        return db.tags_for(self.conn, [self.id[name]])[self.id[name]]


class NumbersTest(Documents):
    def test_the_names(self):
        names = self.numbers().names
        self.assertIn("договор", names)
        self.assertIn("фактура", names)     # a usual type, although nobody has used it
        self.assertNotIn("банки", names)    # a topic is offered only when it is used
        self.assertNotIn("море", names)     # only on photos
        db.add_tags(self.conn, [self.id["Други/scan1.jpg"]], ["банки", "фактури", "документ"])
        names = self.numbers().names
        self.assertIn("банки", names)
        self.assertIn("фактури", names)
        self.assertNotIn("фактура", names)  # the same type in another form
        self.assertNotIn("документ", names)
        db.rename_tag(self.conn, "рецепта", "кулинария")
        db.delete_tag(self.conn, "протокол")
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO tag_alias(name, tag) VALUES ('протокол', ''), ('заповед', 'разпореждане')")
        db.add_tags(self.conn, [self.id["Други/scan1.jpg"]], ["разпореждане"])
        numbers = self.numbers()
        self.assertFalse({"рецепта", "протокол", "заповед"} & set(numbers.names))  # what you have renamed or deleted does not come back
        self.assertIn("заповядвам", [said for said, _ in numbers.words["разпореждане"]])

    def test_words_and_titles(self):
        self.add("Други/a.jpg", "Д О Г О В О Р\nмного други думи на дълъг ред, който не е заглавие")
        self.add("Други/b.jpg", "Според договорите между двете страни фирмата плаща навреме и няма неустойка")
        self.add("Други/c.jpg", "Квитанция\nПлатени 12,00 лв.")
        numbers = self.numbers()
        self.assertEqual([1.0, 0.0, 0.0], [self.value(numbers, f"Други/{x}.jpg", "договор", "title") for x in "abc"])
        self.assertGreater(self.value(numbers, "Други/b.jpg", "договор", "words"), 0)
        self.assertEqual(1.0, self.value(numbers, "Други/c.jpg", "платежен документ", "title"))
        self.assertEqual(0.0, self.value(numbers, "Други/c.jpg", "договор", "words"))

    def test_an_image_is_not_its_own_example(self):
        numbers = self.numbers()
        self.assertEqual(0.0, self.value(numbers, "Други/scan1.jpg", "договор", "examples"))
        self.assertGreater(self.value(numbers, "Други/scan2.jpg", "договор", "examples"), 0)
        db.add_tags(self.conn, [self.id["Други/scan4.jpg"]], ["събития"])
        numbers = self.numbers()
        k = numbers.names.index("събития")
        self.assertFalse(numbers.asked[numbers.ids.index(self.id["Други/scan4.jpg"]), k])  # before that nobody knew the name
        self.assertTrue(numbers.asked[numbers.ids.index(self.id["Други/scan1.jpg"]), k])

    def test_the_images_of_the_same_minutes(self):
        """The files of the sample are one second apart."""
        numbers = self.numbers()
        self.assertAlmostEqual(1 / 2, self.value(numbers, "Други/scan3.jpg", "договор", "neighbours"))   # scan1 has it; scan4 is another kind
        self.assertAlmostEqual(0.0, self.value(numbers, "Други/scan1.jpg", "договор", "neighbours"))     # it does not count itself
        self.assertAlmostEqual(1 / 3, self.value(numbers, "Други/scan2.jpg", "договор", "neighbours"))   # one of two, and one more
        self.assertAlmostEqual(0.0, self.value(numbers, "Други/scan4.jpg", "договор", "neighbours"))

    def test_what_a_model_chose_is_an_example_until_it_is_taken_away(self):
        with self.conn:
            self.conn.execute("UPDATE ocr SET tags = 'гаранция', tags_by = 'Модел-1' WHERE image_id = ?", (self.id["Други/scan2.jpg"],))
        autotag.retag(self.conn)
        self.assertIn("гаранция", self.numbers().names)
        db.remove_tags(self.conn, [self.id["Други/scan2.jpg"]], ["гаранция"])
        self.assertNotIn("гаранция", self.numbers().names)

    def test_known_names_load_no_model(self):
        self.numbers()
        self.assertTrue(suggest.Numbers(self.conn, None, LOOK).ready)
        db.add_tags(self.conn, [self.id["Други/scan1.jpg"]], ["ново име"])
        self.assertFalse(suggest.Numbers(self.conn, None, LOOK).ready)

    def test_pages_of_one_document_help_each_other(self):
        self.add("Други/p1.jpg", "ПРОТОКОЛ\nза концерт", 60)
        self.add("Други/p2.jpg", "продължение на концерта, приети са всички точки", 61)
        self.add("Други/p3.jpg", "хладилник", 62)
        numbers = self.numbers()
        rows = [numbers.ids.index(self.id[f"Други/p{n}.jpg"]) for n in (1, 2, 3)]
        self.assertEqual([g for g in numbers.pages if rows[0] in g], [rows[:2]])
        k = numbers.names.index("протокол")
        together = numbers.chances()[rows, k]
        self.assertGreater(together[1], numbers.alone[rows[1], k])
        self.assertAlmostEqual(together[2], numbers.alone[rows[2], k])


class SuggestionsTest(Documents):
    def test_a_title_gives_a_tag_with_a_reason(self):
        for n in range(3):
            self.add(f"Други/d{n}.jpg", f"ДОГОВОР за наем на лодка {n}", 1000 + 400 * n, tags=["договор"])
        self.add("Други/new.jpg", "ДОГОВОР\nза наем на лодка", 5000)
        self.add("Други/cake.jpg", "Кекс с орехи", 9000)
        self.retag()
        new = self.of("Други/new.jpg")
        self.assertIn("договор", new["auto"])
        info = new["info"]["договор"]
        self.assertEqual("text", info["source"])
        self.assertTrue(0.4 <= info["score"] <= 1)
        self.assertEqual(info["sure"], info["score"] >= db.SURE)
        self.assertTrue(info["note"])
        self.assertEqual(suggest.VERSION, autotag.suggested_by(self.conn))
        self.assertNotIn("договор", self.of("Други/cake.jpg")["tags"])

    def test_a_second_run_writes_nothing(self):
        self.add("Други/new.jpg", "ДОГОВОР за наем на лодка", 5000)
        self.retag()
        before = self.conn.total_changes
        self.retag()
        self.assertEqual(before, self.conn.total_changes)

    def test_what_you_have_said_stays(self):
        self.add("Други/new.jpg", "ДОГОВОР за наем на лодка", 5000)
        self.retag()
        self.assertIn("договор", self.of("Други/new.jpg")["auto"])
        by_hand = "SELECT image_id, tag_id FROM image_tags WHERE source = 'manual' ORDER BY 1, 2"
        before = [tuple(r) for r in self.conn.execute(by_hand)]
        db.remove_tags(self.conn, [self.id["Други/new.jpg"]], ["договор"])
        self.retag()
        self.assertNotIn("договор", self.of("Други/new.jpg")["tags"])
        self.assertEqual(before, [tuple(r) for r in self.conn.execute(by_hand)])

    def test_the_name_of_a_screenshot(self):
        self.add("Други/Screenshot_1.png", "Настройки", 5000, "other")
        self.add("Други/Screenshot_2.png", "", 5001, "photo")
        self.retag()
        self.assertNotIn("скрийншот", self.of("Други/Screenshot_1.png")["tags"])  # you have no such tag
        db.add_tags(self.conn, [self.id["Други/scan4.jpg"]], ["скрийншот"])
        self.retag()
        for name in ("Screenshot_1.png", "Screenshot_2.png"):
            info = self.of(f"Други/{name}")["info"]["скрийншот"]
            self.assertEqual((suggest.SHOT_CHANCE, "по името на файла", True), (info["score"], info["note"], info["sure"]))
        self.assertNotIn("скрийншот", self.of("Други/scan1.jpg")["tags"])

    def test_only_what_is_sure_is_added_to_the_choice_of_a_model(self):
        self.add("Други/new.jpg", "ДОГОВОР за наем на лодка", 5000)
        numbers = self.numbers()
        n = numbers.ids.index(self.id["Други/new.jpg"])
        with self.conn:
            self.conn.execute("UPDATE ocr SET tags = 'наем', tags_by = 'Модел-1' WHERE image_id = ?", (self.id["Други/new.jpg"],))
        for chance, there in ((0.79, False), (0.81, True)):
            with mock.patch.object(suggest.Numbers, "chances", lambda self, *_: setattr(self, "alone", np.ones(self.asked.shape)) or np.where(
                    (np.arange(len(self.ids))[:, None] == n) & (np.array(self.names) == "договор")[None], chance, 0.0)):
                self.retag()
            self.assertEqual(there, "договор" in self.of("Други/new.jpg")["auto"])
            self.assertIn("наем", self.of("Други/new.jpg")["auto"])
        self.assertTrue(self.of("Други/new.jpg")["info"]["наем"]["sure"])  # read by a model

    def test_without_the_models_or_switched_off_it_is_as_before(self):
        self.models = models.Models(self.base / "none", given={"look": fake_models.Look})
        self.retag()
        self.assertEqual("", autotag.suggested_by(self.conn))
        self.models = models.Models(self.base / "models", given=fake_models.given())
        self.retag()
        self.assertEqual(suggest.VERSION, autotag.suggested_by(self.conn))
        for key in ("meaning_enabled", "by_kind_enabled", "text_learn_enabled"):
            db.set_settings(self.conn, {key: "0"})
            self.retag()
            self.assertEqual("", autotag.suggested_by(self.conn), key)
            db.set_settings(self.conn, {key: "1"})
        self.retag()
        with mock.patch.object(suggest, "suggestions", side_effect=RuntimeError("broken")), self.assertLogs("gallery.autotag"):
            self.retag()
        self.assertEqual("", autotag.suggested_by(self.conn))

    def test_how_likely_a_suggestion_has_to_be(self):
        self.add("Други/new.jpg", "ДОГОВОР за наем на лодка", 5000)
        self.retag()
        many = self.conn.execute("SELECT COUNT(*) FROM image_tags WHERE source = 'text'").fetchone()[0]
        db.set_settings(self.conn, {"suggest_chance": "0.99"})
        self.retag()
        self.assertLess(self.conn.execute("SELECT COUNT(*) FROM image_tags WHERE source = 'text'").fetchone()[0], many)
        with self.assertRaises(ValueError):
            db.set_settings(self.conn, {"suggest_chance": "2"})


class WordsTest(unittest.TestCase):
    def test_the_words_of_the_tags(self):
        for name, said in vocabulary.DOCUMENT_WORDS.items():
            self.assertEqual(name, db.normalize_tag(name))
            for phrase in filter(None, map(str.strip, said.split(";"))):
                self.assertTrue(suggest._stems(phrase), phrase)
                self.assertEqual(phrase, phrase.lower())
        self.assertIn("визитка", vocabulary.DOCUMENT_TYPES)
        self.assertNotIn("банки", vocabulary.DOCUMENT_TYPES)


class ChanceApiTest(ApiTest):
    """Sure suggestions, and the ones to check, as the page asks for them."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.id["Други/scan1.jpg"], self.id["Други/scan2.jpg"]
        self.by("signals-2")
        with self.conn:
            for image, tag, source, score in ((self.a, "наем", "text", 0.92), (self.a, "лодка", "text", 0.5), (self.b, "гаранция", "text", 0.6), (self.b, "вело", "folder", None)):
                self.conn.execute("INSERT INTO image_tags(image_id, tag_id, source, score) VALUES (?, ?, ?, ?)", (image, db._tag_id(self.conn, tag), source, score))

    def by(self, version):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('suggested_by', ?)", (version,))

    def shown(self, chance):
        return {i["id"] for i in self.ask(review=1, chance=chance)["items"]}

    def test_the_two_groups(self):
        self.assertEqual(({self.a}, {self.a, self.b}, {self.a, self.b}), (self.shown("sure"), self.shown("check"), self.shown("")))
        info = next(i for i in self.ask(review=1)["items"] if i["id"] == self.a)["info"]
        self.assertEqual((True, False), (info["наем"]["sure"], info["лодка"]["sure"]))
        with self.assertRaises(Exception):
            self.ask(review=1, chance="maybe")
        self.by("")  # the older ways promise more than they keep
        self.assertEqual((set(), {self.a, self.b}), (self.shown("sure"), self.shown("check")))

    def test_only_the_sure_ones_are_confirmed(self):
        self.post("/api/tags/confirm", ids=[self.a, self.b], tags=[], chance="sure")
        tags = db.tags_for(self.conn, [self.a, self.b])
        self.assertEqual((["наем"], ["лодка"], []), (tags[self.a]["confirmed"], tags[self.a]["auto"], tags[self.b]["confirmed"]))
        self.post("/api/undo")
        self.assertIn("наем", db.tags_for(self.conn, [self.a])[self.a]["auto"])

    def test_only_the_ones_to_check_are_confirmed(self):
        self.post("/api/tags/confirm", ids=[self.a, self.b], tags=[], chance="check")
        tags = db.tags_for(self.conn, [self.a])[self.a]
        self.assertEqual((["лодка"], ["наем"]), (tags["confirmed"], tags["auto"]))
        with self.assertRaises(Exception):
            self.post("/api/tags/confirm", ids=[self.a], tags=[], chance="maybe")

    def test_how_many_photos_each_group_has(self):
        counts = db.view_counts(self.conn)
        self.assertEqual((2, 1, 2), (counts["review"], counts["sure"], counts["check"]))


class WholePathTest(Meaning):
    """A new file becomes a document with a text, vectors and tags, and is found. Nothing asks the network."""

    def test_a_new_document(self):
        texts = {"нов.jpg": "ДОГОВОР\nза наем на лодка от 07.08.2024 г.\nНаемателят плаща 300 лв. всеки месец на собственика, до пето число."}
        reads = fake_models.Reader(texts)
        self.models.given["reader"] = lambda: reads
        patches = [mock.patch("gallery.ai.available", return_value=(True, "")), mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
                   mock.patch.object(ocr, "available", return_value=(False, "none"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        db.set_settings(self.conn, {"ocr_enabled": "1"})
        tagger = autotag.AutoTagger(self.db, self.base / "models")
        tagger.models = self.models
        self.addCleanup(tagger.stop)
        tagger.start()

        def run():
            tagger.open_folders([str(self.pics)])
            wait_for(lambda: not tagger.busy, 30)
            self.assertEqual("ready", tagger.status["state"], tagger.status)

        for n in range(3):  # what the user has tagged before
            self.picture(f"Други/d{n}.jpg", 1000 + 400 * n)
            texts[f"d{n}.jpg"] = f"ДОГОВОР\nза наем на лодка номер {n}"
        db.scan_root(self.conn, self.root)
        ids = [r[0] for r in self.conn.execute("SELECT id FROM images WHERE name LIKE 'd_.jpg'")]
        with self.conn:
            self.conn.executemany("UPDATE images SET kind = 'document', kind_by = 'manual' WHERE id = ?", [(n,) for n in ids])
        db.add_tags(self.conn, ids, ["договор"])
        run()
        self.picture("Други/нов.jpg", 5000)
        db.scan_root(self.conn, self.root)
        i = self.conn.execute("SELECT id FROM images WHERE name = 'нов.jpg'").fetchone()[0]
        with self.conn:  # the stand-in for the image model does not know what paper looks like
            self.conn.execute("UPDATE images SET kind = 'document', kind_by = 'manual' WHERE id = ?", (i,))
        run()
        row = self.conn.execute("SELECT o.text, o.reader, x.vectors FROM ocr o JOIN text_index x ON x.image_id = o.image_id WHERE o.image_id = ?", (i,)).fetchone()
        self.assertEqual((texts["нов.jpg"], "ppocr-1"), (row[0], row[1]))
        self.assertTrue(row[2])
        tags = db.tags_for(self.conn, [i])[i]
        self.assertIn("договор", tags["auto"])
        self.assertTrue(re.search("договор|текст|документ", tags["info"]["договор"]["note"]))
        ranked, without = self.ranker.rank(self.conn, "наем на лодка")
        self.assertIn(i, ranked.show(db.matching(self.conn, ""))[0])
        self.assertIn(i, {x["id"] for x in db.search(self.conn, "таг:договор")["items"]})
        self.assertEqual(1, sum(Path(p).name == "нов.jpg" for p in reads.asked))


if __name__ == "__main__":
    unittest.main()
