"""The trial tagger, with invented documents and vectors. No model is loaded."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import search_eval as ev  # noqa: E402
import tag_trials as tags  # noqa: E402

CAR, HOUSE, BOAT = np.eye(3)


def image(path: str = "a.jpg", taken: str = "2024-05-01T10:00:00", kind: str = "document") -> dict:
    return {"path": path, "taken": taken, "mtime": 0.0, "kind": kind}


class LearnedTest(unittest.TestCase):
    def test_one_example_is_enough(self):
        found = tags.learned({1: CAR, 2: HOUSE, 3: CAR + 0.1 * HOUSE, 4: HOUSE}, {1: {"кола"}, 2: {"къща"}}, {3, 4})
        self.assertGreater(found[3, "кола"], 0.7)
        self.assertLess(found[3, "къща"], 0.3)
        self.assertGreater(found[4, "къща"], 0.7)

    def test_without_examples_or_without_a_text_there_is_no_answer(self):
        self.assertEqual({}, tags.learned({1: CAR}, {}, {1}))
        self.assertEqual({}, tags.learned({1: CAR}, {1: {"кола"}}, {2}))


class NumbersTest(unittest.TestCase):
    def test_standing_is_measured_over_the_documents_and_then_inside_one(self):
        # the first name is near to everything, so it says nothing; the second one is near only to document 2
        near = {1: np.array([0.9, 0.1, 0.2]), 2: np.array([0.9, 0.8, 0.2]), 3: np.array([0.9, 0.1, 0.3])}
        of_all, here = tags.standing(near)
        self.assertAlmostEqual(0.0, of_all[2][0], places=3)
        self.assertGreater(of_all[2][1], 1.3)
        self.assertEqual(1, int(here[2].argmax()))
        self.assertEqual(({}, {}), tags.standing({}))

    def test_fit_finds_the_column_that_matters(self):
        rng = np.random.default_rng(1)
        x = np.c_[rng.normal(size=400), rng.normal(size=400), np.ones(400)]
        w = tags.fit(x, (x[:, 0] + 0.3 * rng.normal(size=400) > 0.5).astype(float))
        self.assertGreater(w[0], 5 * abs(w[1]))
        self.assertTrue(np.isfinite(w).all())
        self.assertLess(w[-1], 0)  # fewer than half are right

    def test_the_best_piece_of_an_image_counts(self):
        vectors = SimpleNamespace(owner=np.array([7, 7, 8]), vectors=np.stack([CAR, HOUSE, BOAT]), vector={"кола": CAR, "къща": HOUSE}.get)
        near = tags.near(vectors, ["кола", "къща"])
        self.assertEqual([1.0, 1.0], near[7].tolist())
        self.assertEqual([0.0, 0.0], near[8].tolist())


class SignalsTest(unittest.TestCase):
    NAMES = {"договор": {100}, "кола": {100}, "скрийншот": {100}}  # already on another document

    def way(self, images: dict, texts: dict | None = None, vectors: dict | None = None, near: dict | None = None, labels=None, names: dict | None = None, documents: dict | None = None) -> tags.Signals:
        corpus = SimpleNamespace(images=images, texts=texts or {})
        zero = {i: np.zeros(3) for i in images}
        return tags.Signals(corpus, names or self.NAMES, vectors or {}, near or zero, zero, labels, documents)

    def test_neighbours_in_time_of_the_same_kind(self):
        way = self.way({1: image(), 2: image(taken="2024-05-01T10:02:00"), 3: image(taken="2024-05-01T11:00:00"), 4: image(taken="2024-05-01T10:01:00", kind="photo"),
                        5: image(taken="2024-05-01T09:59:00")})
        beside = lambda sure: way.numbers({1}, sure)[1, "кола"][tags.SIGNALS.index("neighbours")]
        self.assertAlmostEqual(1 / 2, beside({2: {"кола"}}))
        self.assertAlmostEqual(2 / 3, beside({2: {"кола"}, 5: {"кола"}}))  # two say more than one
        self.assertAlmostEqual(1 / 3, beside({2: {"кола"}, 5: {"къща"}}))
        self.assertEqual(0.0, beside({3: {"кола"}}))  # an hour later
        self.assertEqual(0.0, beside({4: {"кола"}}))  # a photo

    def test_the_name_in_another_form_is_said_in_the_text(self):
        way = self.way({1: image(), 2: image()}, {1: "Подписване на договора за наем", 2: "Разговор"})
        said = way.numbers({1, 2}, {})
        self.assertEqual([1.0, 0.0], [said[i, "договор"][tags.SIGNALS.index("said")] for i in (1, 2)])

    def test_tags_come_with_a_chance_learned_on_other_documents(self):
        with tempfile.TemporaryDirectory() as folder:
            head = ("image", "part", "topic", "doc", "type", "date", "issuer", "amount", "tags", "skip")
            rows = [(i, "dev", f"t{i}", f"d{i}", "", "", "", "", "договор" if i % 2 else "", "") for i in range(1, 21)]
            ev.write_tsv(Path(folder) / "documents.tsv", head, rows)
            labels = ev.Labels(Path(folder), "dev")
        images = {i: image(f"/x/{i}.jpg", f"2024-05-{i:02}T10:00:00") for i in range(1, 21)} | {30: image("/x/30.jpg"), 31: image("/x/Screenshot_20240501.png")}
        texts = {i: "Договор за наем" if i % 2 else "Рецепта за баница" for i in range(1, 21)} | {30: "Договорът е подписан", 31: "Рецепта"}
        way = self.way(images, texts, labels=labels)
        found = way.tag({30, 31}, {}, {})
        self.assertGreater(found[30]["договор"], 0.9)
        self.assertLessEqual(found[30]["договор"], 1.0)
        self.assertEqual({"скрийншот": tags.SHOT_CHANCE}, found[31])  # by the name of the file, and nothing that is not likely
        self.assertEqual({"договор"}, set(found[30]))

    def test_a_tag_that_only_this_document_has_is_not_known_yet(self):
        labels = SimpleNamespace(group={"doc": {1: "d1", 2: "d1", 3: "d3"}})
        way = self.way({i: image() for i in (1, 2, 3)}, labels=labels, names={"договор": {1, 2}, "кола": {2, 3}, "скрийншот": {3}})
        self.assertEqual({(1, "кола"), (1, "скрийншот"), (3, "договор"), (3, "кола")}, set(way.numbers({1, 3}, {})))
        way = self.way({i: image() for i in (1, 7, 8)}, labels=labels, names={"договор": {7, 8}, "кола": {1, 7}, "скрийншот": {1}}, documents={1: "d1", 7: "h1", 8: "h1"})
        self.assertEqual({(8, "кола"), (8, "скрийншот")}, set(way.numbers({8}, {})))  # a document of the other part

    def test_the_weights_do_not_see_the_documents_that_are_asked_for(self):
        with tempfile.TemporaryDirectory() as folder:
            head = ("image", "part", "topic", "doc", "type", "date", "issuer", "amount", "tags", "skip")
            ev.write_tsv(Path(folder) / "documents.tsv", head, [(i, "dev", f"t{i}", f"d{i}", "", "", "", "", "кола" if i < 6 else "", "") for i in range(1, 13)])
            labels = ev.Labels(Path(folder), "dev")
        way, seen = self.way({i: image() for i in range(1, 13)}, labels=labels), []
        numbers = way.numbers
        way.numbers = lambda images, sure: seen.extend(images) or numbers(images, sure)
        way.weights({}, without={1, 7})
        self.assertEqual(set(range(1, 13)) - {1, 7}, set(seen))


class NamesTest(unittest.TestCase):
    def test_names_of_photos_of_folders_and_of_the_model_are_not_for_documents(self):
        with tempfile.TemporaryDirectory() as folder:
            conn = sqlite3.connect(Path(folder) / "gallery.db")
            conn.executescript("""CREATE TABLE images(id INTEGER PRIMARY KEY, kind); CREATE TABLE tags(id INTEGER PRIMARY KEY, name); CREATE TABLE image_tags(image_id, tag_id, source);
                INSERT INTO images VALUES (1, 'document'), (2, 'photo'), (3, 'other');
                INSERT INTO tags VALUES (1, 'договор'), (2, 'море'), (3, 'папка'), (4, 'документ'), (5, 'етикет'), (6, 'екран');
                INSERT INTO image_tags VALUES (1, 1, 'manual'), (2, 2, 'manual'), (1, 3, 'folder'), (1, 4, 'manual'), (3, 5, 'file'), (3, 1, 'file'), (3, 6, 'auto');""")
            conn.close()
            self.assertEqual({"договор": {1, 3}, "етикет": {3}}, tags.names_on_documents(Path(folder)))


if __name__ == "__main__":
    unittest.main()
