"""The search by meaning: vectors in the background, ranking with them, model files. Invented data and small stand-ins for the models."""

import contextlib
import dataclasses
import hashlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fake_models  # noqa: E402
from gallery import ai, autotag, db, kinds, meaning, models, ocr, ranker  # noqa: E402
from test_ranker import ApiTest, Gallery  # noqa: E402

LONG = "\n".join(f"Ред {n} с много думи за нещо друго." for n in range(60))


def wait_for(ready, seconds=10):
    end = time.monotonic() + seconds
    while not ready():
        if time.monotonic() > end:
            raise AssertionError("waited too long")
        time.sleep(0.01)


class Meaning(Gallery):
    def setUp(self):
        super().setUp()
        self.models = models.Models(self.base / "models", given=fake_models.given())
        self.ranker = ranker.Ranker(self.models)

    def embed(self, **more):
        with self.models.use("text") as text, self.models.use("look") as look:
            meaning.usual(self.conn, text)
            autotag.embed_pending(self.conn, look)
            return meaning.embed_texts(self.conn, text, **more)

    def ready(self):
        self.embed()
        for key in models.SEARCH:
            with self.models.use(key):
                pass

    def vectors(self):
        return {(r[0], r[1]): r[2] for r in self.conn.execute("SELECT image_id, part, vec FROM text_vectors")}


class PiecesTest(unittest.TestCase):
    def test_pieces_begin_with_the_end_of_the_one_before(self):
        lines = [f"ред {n} " + "дума " * 10 for n in range(20)]
        found = [p for p, _, _ in meaning.pieces("\n".join(lines), 200, 70)]
        self.assertTrue(all(len(p) <= 200 + 70 for p in found))
        self.assertEqual([" ".join(x.split()) for x in lines], list(dict.fromkeys(x for p in found for x in p.splitlines())))
        self.assertEqual(found[0].splitlines()[-1], found[1].splitlines()[0])
        self.assertEqual([], meaning.pieces(""))
        self.assertEqual(2, len(meaning.pieces("а" * 150, 100, 0)))

    def test_a_piece_knows_where_in_the_text_it_is(self):
        text = "  Договор   за наем\n\n\t на лодка\r\n" + "много думи на един ред " * 12 + "\nПодпис:   Ана  "
        found = meaning.pieces(text, 100, 40)
        for piece, start, stop in found:
            self.assertEqual(piece.split(), text[start:stop].split())
            self.assertFalse(text[start].isspace())
        self.assertEqual((2, len(text) - 2), (found[0][1], found[-1][2]))


class IndexTest(Meaning):
    """The vectors of the texts, made in the background."""

    def test_what_is_ready_is_not_made_again(self):
        self.assertEqual(meaning.ready(self.conn), {"done": 0, "total": 4})
        self.assertEqual(self.embed(), 4)
        self.assertEqual(meaning.ready(self.conn), {"done": 4, "total": 4})
        with self.models.use("text") as text:
            before = len(text.asked)
            self.assertEqual(meaning.embed_texts(self.conn, text), 0)
            self.assertEqual(len(text.asked), before)
            self.write("Други/scan2.jpg", "Гаранция за хладилник")
            self.assertEqual(meaning.ready(self.conn)["done"], 3)
            self.assertEqual(meaning.embed_texts(self.conn, text), 1)
            self.assertEqual(text.asked[before:], ["Гаранция за хладилник"])

    def test_a_stop_after_every_piece(self):
        for name in ("scan1", "scan2", "scan3"):
            self.write(f"Други/{name}.jpg", LONG.replace("Ред", name))
        made = []  # pieces of texts that were finished, so nothing of them is asked for again
        for steps in range(1, 30):
            left = iter(range(steps))
            with self.models.use("text") as text:
                before = len(text.asked)
                finished = set(meaning.pending(self.conn))
                meaning.embed_texts(self.conn, text, stopped=lambda: next(left, None) is None)
                now = text.asked[before:]
            finished -= set(meaning.pending(self.conn))
            self.assertFalse(set(now) & set(made))
            made += [p for i in finished for p, _, _ in meaning.pieces(self.conn.execute("SELECT text FROM ocr WHERE image_id = ?", (i,)).fetchone()[0])]
            parts = {i for i, _ in self.vectors()}
            self.assertFalse(parts & set(meaning.pending(self.conn)))  # nothing half done
            if not meaning.pending(self.conn):
                break
        after = self.vectors()
        with self.conn:
            self.conn.execute("DELETE FROM text_index")
        self.embed()
        self.assertEqual(self.vectors(), after)
        self.assertGreater(len(after), 9)

    def test_a_text_corrected_meanwhile_waits(self):
        with self.models.use("text") as text:
            real = text.vector

            def slow(piece):
                if "НАЕМ" in piece:
                    self.write("Други/scan1.jpg", "Поправен текст за велосипед")
                return real(piece)

            with mock.patch.object(text, "vector", slow):
                meaning.embed_texts(self.conn, text)
        self.assertEqual(meaning.pending(self.conn), [self.id["Други/scan1.jpg"]])
        self.assertNotIn((self.id["Други/scan1.jpg"], 0), self.vectors())

    def test_a_few_letters_are_no_text(self):
        self.write("Други/scan5.jpg", "а 12 б")
        self.embed()
        self.assertEqual(meaning.pending(self.conn), [])
        self.assertNotIn(self.id["Други/scan5.jpg"], {i for i, _ in self.vectors()})

    def test_another_model_makes_them_again(self):
        self.embed()
        with mock.patch.object(meaning, "MODEL", "other"):
            self.assertEqual(len(meaning.pending(self.conn)), 4)

    def test_deleted_and_missing_images(self):
        self.embed()
        gone, away = self.id["Други/scan1.jpg"], self.id["Други/scan2.jpg"]
        with self.conn:
            self.conn.execute("DELETE FROM images WHERE id = ?", (gone,))
            self.conn.execute("UPDATE images SET missing = 1 WHERE id = ?", (away,))
        self.assertEqual({i for i, _ in self.vectors()} & {gone, away}, {away})  # they wait for the disk to come back
        self.assertEqual(meaning.ready(self.conn), {"done": 2, "total": 2})
        with self.conn:
            self.conn.execute("UPDATE images SET missing = 0 WHERE id = ?", (away,))
        self.assertEqual(meaning.pending(self.conn), [])


class RankTest(Meaning):
    def setUp(self):
        super().setUp()
        self.ready()

    def test_other_words_and_another_language(self):
        for query, right in (("документ за плавателен съд", "scan1"), ("boat for rent", "scan1"), ("bicycle", "scan2"), ("сладкиш", "scan3"), ("музика на живо", "scan4")):
            sure, near = self.show(query)
            self.assertEqual(sure[:1], [right], query)

    def test_a_photo_by_its_look(self):
        for name, color in (("Други/a.jpg", (20, 150, 40)), ("Други/b.jpg", (30, 60, 220))):
            fake_models.Image.new("RGB", (50, 41), color).save(self.pics / name)
        db.scan_root(self.conn, self.root)
        self.id = {Path(r["path"]).relative_to(self.pics).as_posix(): r["id"] for r in self.conn.execute("SELECT id, path FROM images")}
        self.embed()
        self.assertEqual(self.show("разходка в зелена гора")[0], ["a"])
        ranked, _ = self.ranker.rank(self.conn, "зелена гора")
        item = db.search(self.conn, among=[self.id["Други/a.jpg"]])["items"][0]
        self.assertEqual(ranker.reasons(self.conn, ranked, [item])[item["id"]]["how"], "look")

    def test_a_search_without_an_answer_shows_no_page_of_results(self):
        sure, near = self.show("космическа ракета")
        self.assertEqual((sure, near), ([], []))

    def test_filters_and_meaning(self):
        self.assertEqual(self.show("bicycle", kind="photo"), ([], []))
        self.assertEqual(self.show("bicycle таг:договор"), ([], []))
        self.assertEqual(self.show("bicycle папка:други")[0], ["scan2"])
        self.assertEqual(self.show("bicycle -велосипед"), ([], []))

    def test_nothing_that_exact_search_finds_is_lost(self):
        for query in ("лодка", "море", "вила", "scan", "договор за наем", "IMG_20230615_120000", "0615", "лв", "карт", "снимки", "и"):
            exact = {Path(i["name"]).stem for i in db.search(self.conn, query)["items"]}
            self.assertTrue(exact, query)
            self.assertLessEqual(exact, set(sum(self.show(query), [])), query)

    def test_why_by_meaning(self):
        ranked, without = self.ranker.rank(self.conn, "boat for rent")
        self.assertEqual(without, "")
        i = self.id["Други/scan1.jpg"]
        why = ranker.reasons(self.conn, ranked, db.search(self.conn, among=[i])["items"])[i]
        self.assertEqual((why["how"], why["at"][0]), ("meaning", 0))
        self.assertTrue(why["text"].startswith("ДОГОВОР ЗА НАЕМ НА ЛОДКА Сключен"))
        self.assertLessEqual(len(why["text"]), ranker.MEANING)

    def test_the_nearest_piece(self):
        self.write("Други/scan5.jpg", f"{LONG}\nНакрая: гориво за корабче.")
        self.embed()
        ranked, _ = self.ranker.rank(self.conn, "boat")
        i = self.id["Други/scan5.jpg"]
        start, stop = ranked.near.why(i)
        self.assertIn("корабче", self.conn.execute("SELECT text FROM ocr WHERE image_id = ?", (i,)).fetchone()[0][start:stop])

    def taken(self, name, when):
        with self.conn:
            self.conn.execute("UPDATE images SET taken = ? WHERE id = ?", (when, self.id[name]))

    def score(self, query, name):
        ranked, _ = self.ranker.rank(self.conn, query)
        return ranked.scores[self.id[name]], ranked.own[self.id[name]]

    def test_pages_of_one_document_help_each_other(self):
        first, second = "Други/scan1.jpg", "Други/scan5.jpg"
        self.write(second, "Продължение: наем и ток за лодка")
        self.embed()
        self.taken(first, "2021-03-05 10:00:00")
        found = {}
        for when in ("2021-03-05 10:04:00", "2021-03-05 10:06:00"):
            self.taken(second, when)
            found[when] = self.score("boat for rent", second)
        (beside, own), (alone, same) = found.values()
        self.assertGreater(beside, alone + 0.01)
        self.assertEqual(own, same)  # so another page never makes it sure
        self.taken(second, "2021-03-05 10:00:00")
        self.write(second, "Рецепта за кекс")
        self.embed()
        ranked, _ = self.ranker.rank(self.conn, "boat for rent")
        self.assertEqual(ranked.near.space.pairs[0].tolist(), [])  # taken together, but another thing

    def test_photos_of_one_view_help_each_other(self):
        for name, color in (("Други/a.jpg", (20, 150, 40)), ("Други/b.jpg", (10, 160, 30)), ("Други/c.jpg", (30, 60, 220))):
            fake_models.Image.new("RGB", (50, 41), color).save(self.pics / name)
        db.scan_root(self.conn, self.root)
        self.id = {Path(r["path"]).relative_to(self.pics).as_posix(): r["id"] for r in self.conn.execute("SELECT id, path FROM images")}
        self.embed()
        ranked, _ = self.ranker.rank(self.conn, "зелена гора")
        space = ranked.near.space
        pairs = {(int(space.ids[a]), int(space.ids[b])) for a, b in zip(*space.pairs)}
        a, b, c = (self.id[f"Други/{x}.jpg"] for x in "abc")
        self.assertLessEqual({(a, b), (b, a)}, pairs)
        self.assertFalse([p for p in pairs if c in p])
        scores = np.zeros(len(space.ids))
        scores[[space.at[a], space.at[c]]] = 0.9, 0.7
        best = space.best_mate(scores)
        self.assertEqual([best[space.at[i]] for i in (a, b, c)], [0.0, 0.9, 0.7])

    def test_what_the_best_document_says_is_searched_too(self):
        self.write("Други/scan5.jpg", "Още нещо за лодка")
        self.embed()
        ranked, _ = self.ranker.rank(self.conn, "rent")
        near, at = ranked.near, ranked.near.space.at
        self.assertEqual(max(ranked.scores, key=ranked.scores.get), self.id["Други/scan1.jpg"])
        i, photo = at[self.id["Други/scan5.jpg"]], at[self.id["Вила 2023/лодка на брега.jpg"]]
        self.assertGreater(near.and_like(at[self.id["Други/scan1.jpg"]]).text[i], near.text[i] + 0.5)
        self.assertIs(near.and_like(photo), near)
        self.assertLess(ranked.own[self.id["Други/scan5.jpg"]], ranked.scores[self.id["Други/scan5.jpg"]])

    def test_why_a_page_is_shown_that_does_not_fit_itself(self):
        ranked, _ = self.ranker.rank(self.conn, "bicycle")
        i = self.id["Други/scan3.jpg"]
        ranked = dataclasses.replace(ranked, beside={i})
        items = db.search(self.conn, among=[i])["items"]
        self.assertEqual(ranker.reasons(self.conn, ranked, items)[i]["how"], "beside")

    def test_a_text_without_vectors_is_found_by_its_words(self):
        self.write("Други/scan5.jpg", "Касова бележка за пералня")
        self.assertEqual(self.first("пералня"), "scan5")

    def test_the_middle_of_a_few_numbers_says_nothing(self):
        few, many = np.linspace(0, 1, 15), np.linspace(0, 1, 500)
        np.testing.assert_allclose(meaning.standing(few, (0.5, 2.0)), (few - 0.5) / 2)
        self.assertAlmostEqual(float(meaning.standing(many, (9, 9)).mean()), 0)
        self.assertEqual(set(meaning.standing(np.ones(300), (0, 1)).tolist()), {0.0})

    def test_a_large_gallery_asks_for_more(self):
        self.assertEqual([round(ranker.by_meaning(n).sure, 2) for n in (5, 1600, 3200, 10_000)], [1.0, 1.0, 1.1, 1.26])


class AskTest(Meaning):
    """When the models are not ready."""

    def test_without_the_models(self):
        alone = ranker.Ranker(models.Models(self.base / "models"))
        got, without = alone.rank(self.conn, "лодка")
        self.assertEqual((without, got.limits), ("model", ranker.BY_WORDS))
        self.assertEqual(alone.models.states()[0]["state"], "missing")

    def test_switched_off(self):
        self.ready()
        db.set_settings(self.conn, {"meaning_enabled": "0"})
        self.assertEqual(self.ranker.rank(self.conn, "bicycle")[1], "off")
        self.assertEqual(self.show("bicycle"), ([], []))

    def test_first_by_words_and_then_by_meaning(self):
        self.embed()
        self.models._loaded.clear()
        got, without = self.ranker.rank(self.conn, "bicycle")
        self.assertEqual((without, got.near), ("loading", None))
        wait_for(lambda: not self.ranker.without(self.conn))
        self.assertEqual(self.ranker.rank(self.conn, "bicycle")[1], "")

    def test_the_usual_searches_are_made_when_nobody_has_made_them(self):
        for key in models.SEARCH:
            with self.models.use(key):
                pass
        self.assertEqual(self.ranker.rank(self.conn, "bicycle")[1], "loading")
        wait_for(lambda: not self.ranker.without(self.conn))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM phrase_vectors").fetchone()[0], len(set(meaning.USUAL)))

    def test_a_broken_model_does_not_break_the_search(self):
        self.ready()
        with mock.patch.object(fake_models.Text, "vector", side_effect=RuntimeError("bad")), self.assertLogs("gallery.ranker"):
            got, without = self.ranker.rank(self.conn, "лодка")
        self.assertEqual((without, len(got.show(db.matching(self.conn))[0])), ("failed", 3))
        self.assertEqual(self.ranker.rank(self.conn, "лодка")[1], "")  # the next time it may work
        self.ranker._vectors.clear()
        self.models._loaded.clear()
        self.models.given["text"] = mock.Mock(side_effect=ValueError("no memory"))
        self.models.prepare()
        wait_for(lambda: self.models.broken("text"))
        self.assertEqual(self.ranker.rank(self.conn, "лодка")[1], "model")
        self.assertIn("no memory", next(s["message"] for s in self.models.states() if s["key"] == "text"))

    def test_after_an_update_without_its_new_libraries_the_page_says_what_to_do(self):
        self.models.given["text"] = mock.Mock(side_effect=ModuleNotFoundError("No module named 'onnxruntime'", name="onnxruntime"))
        self.models.prepare()
        wait_for(lambda: self.models.broken("text"))
        message = next(s["message"] for s in self.models.states() if s["key"] == "text")
        self.assertIn("onnxruntime", message)
        self.assertIn("uv sync", message)
        self.assertEqual(self.ranker.rank(self.conn, "лодка")[1], "model")

    def test_the_program_does_not_end_while_somebody_is_inside_a_model(self):
        """Before Python 3.14 a thread that is inside a library at that moment takes the whole program down with an error."""
        began, go = threading.Event(), threading.Event()

        def slow():
            began.set()
            go.wait(10)
            return fake_models.Text()

        self.models.given["text"] = slow
        tagger = autotag.AutoTagger(self.db, self.base / "models")
        tagger.models = self.models
        self.models.prepare()
        self.assertTrue(began.wait(10))
        ending = threading.Thread(target=tagger.stop)
        ending.start()
        ending.join(0.3)
        self.assertTrue(ending.is_alive())
        go.set()
        ending.join(10)
        self.assertFalse(ending.is_alive())
        self.assertFalse(any(self.models._users.values()))
        with self.assertRaises(models.NoModel), self.models.use("look"):
            pass
        self.assertFalse(self.models.broken(*models.SEARCH))

    def test_only_the_newest_of_the_waiting_searches_is_made(self):
        self.ready()
        busy, go, asked = threading.Event(), threading.Event(), []

        def slow(model, text):
            asked.append(text)
            busy.set()
            go.wait(10)
            return np.eye(1, 1024, dtype=np.float32)[0]

        def search(text):
            conn = db.connect(self.db)
            try:
                out[text] = self.ranker.rank(conn, text)[1]
            finally:
                conn.close()

        out: dict[str, str] = {}
        with mock.patch.object(fake_models.Text, "vector", slow):
            threads = [threading.Thread(target=search, args=(t,)) for t in ("б", "бо", "boat")]
            threads[0].start()
            busy.wait(10)
            for n, t in enumerate(threads[1:], 2):
                t.start()
                wait_for(lambda: self.ranker._last >= n)
            go.set()
            for t in threads:
                t.join(10)
        self.assertEqual((asked, out), (["б", "boat"], {"б": "", "бо": "loading", "boat": ""}))

    def test_the_vectors_of_the_last_searches_are_kept(self):
        self.ready()
        self.ranker.rank(self.conn, "boat")
        self.models._loaded.clear()
        db.add_tags(self.conn, [self.id["Други/scan5.jpg"]], ["ново"])  # another order may come out, but no model is needed
        self.assertEqual(self.ranker.rank(self.conn, "boat", again=True)[1], "")
        self.assertFalse(self.models.loaded("text"))


class WorkerTest(Meaning):
    """The whole way in the background."""

    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute("DELETE FROM vocab")
            self.conn.execute("UPDATE images SET kind_by = 'manual'")
        available = mock.patch("gallery.ai.available", return_value=(True, ""))
        available.start()
        self.addCleanup(available.stop)
        self.tagger = autotag.AutoTagger(self.db, self.base / "models")
        self.tagger.models = self.models
        self.addCleanup(self.tagger.stop)

    def run_all(self):
        self.tagger.open_folders([str(self.pics)])
        wait_for(lambda: not self.tagger.busy)
        self.assertEqual(self.tagger.status["state"], "ready", self.tagger.status)

    def test_everything_is_made_once(self):
        by_hand = lambda: [tuple(r) for r in self.conn.execute("SELECT image_id, tag_id FROM image_tags WHERE source = 'manual' ORDER BY 1, 2")]
        before = by_hand()
        self.tagger.start()
        self.run_all()
        self.assertEqual(meaning.ready(self.conn), {"done": 4, "total": 4})
        self.assertEqual(autotag.pending(self.conn, ai.DEFAULT_MODEL), [])
        with self.models.use("text") as text, self.models.use("look") as look:
            counts = len(text.asked), len(look.asked)
            self.tagger.request()
            wait_for(lambda: not self.tagger.busy)
            self.assertEqual((len(text.asked), len(look.asked)), counts)
        self.assertEqual(by_hand(), before)

    def test_what_has_a_text_does_not_wait_for_the_reading(self):
        """After an update the reading of all pages again takes up to an hour."""
        db.set_settings(self.conn, {"ocr_enabled": "1"})
        seen = []

        def read(conn, *args):
            seen.append(meaning.ready(conn))
            return 0

        self.tagger.start()
        with mock.patch.object(autotag.ocr, "chosen", return_value="ppocr-1"), mock.patch.object(autotag.ocr, "pending", return_value=[1]), \
                mock.patch.object(autotag.ocr, "count_pending", return_value=1), mock.patch.object(autotag.ocr, "run_pending", side_effect=read):
            self.run_all()
        self.assertEqual(seen[0], {"done": 4, "total": 4})

    def test_a_changed_tag_loads_no_model(self):
        self.tagger.start()
        self.run_all()
        self.models._loaded.clear()
        db.add_tags(self.conn, [1], ["нещо"])
        self.tagger.request(full=False)
        wait_for(lambda: not self.tagger.busy)
        self.assertEqual((self.tagger.status["state"], self.models._loaded), ("ready", {}))

    def test_without_the_models_of_the_search_the_rest_goes_on(self):
        del self.models.given["english"]
        self.tagger.start()
        self.run_all()
        self.assertEqual(meaning.ready(self.conn)["done"], 0)

    def test_a_text_model_that_does_not_load_stops_no_tags(self):
        self.models.given["text"] = mock.Mock(side_effect=ValueError("no memory"))
        self.tagger.start()
        with self.assertLogs("gallery.autotag"), mock.patch.object(autotag, "retag", wraps=autotag.retag) as retag:
            self.run_all()
            self.tagger.request()
            wait_for(lambda: not self.tagger.busy)
        self.assertGreaterEqual(retag.call_count, 2)
        self.assertEqual(self.models.given["text"].call_count, 1)  # it is not tried at every round
        self.assertEqual(meaning.ready(self.conn)["done"], 0)

    def test_switched_off_while_the_texts_are_prepared(self):
        self.tagger.start()
        with mock.patch.object(meaning, "embed_texts", wraps=meaning.embed_texts) as embed:
            real = fake_models.Text.vector

            def vector(model, text):
                if embed.called:
                    with contextlib.closing(db.connect(self.db)) as conn:
                        db.set_settings(conn, {"meaning_enabled": "0"})
                return real(model, text)

            with mock.patch.object(fake_models.Text, "vector", vector):
                self.run_all()
        self.assertLessEqual(meaning.ready(self.conn)["done"], 1)

    def test_it_stands_still_while_somebody_searches(self):
        with mock.patch.object(models, "QUIET", 0.5):
            self.models.searching()
            began = time.monotonic()
            self.models.give_way()
            self.assertGreater(time.monotonic() - began, 0.4)
            self.models.searching()
            began = time.monotonic()
            self.models.give_way(lambda: True)  # a stop does not wait for the search
            self.assertLess(time.monotonic() - began, 0.3)

    def test_descriptions_of_the_looks_are_known_after_the_first_time(self):
        texts = meaning.LookTexts(self.conn, ai.DEFAULT_MODEL, lambda: self.models.use("look"))
        with self.models.use("look") as look:
            first = kinds.looks(texts, look.embed_images([fake_models.Image.new("RGB", (4, 4), "red")]))
            asked = len(look.asked)
            again = kinds.looks(texts, look.embed_images([fake_models.Image.new("RGB", (4, 4), "red")]))
            self.assertEqual(len(look.asked), asked)
            np.testing.assert_allclose(first, kinds.looks(look, look.embed_images([fake_models.Image.new("RGB", (4, 4), "red")])), rtol=1e-5)
        np.testing.assert_array_equal(first, again)


class FilesTest(unittest.TestCase):
    """The files of the models, with a small invented one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.right = b"weights" * 100
        self.file = models.File("some/model", "abc", "onnx/model.onnx", len(self.right), hashlib.sha256(self.right).hexdigest())
        files = mock.patch.dict(models.FILES, {"text": [self.file]})
        files.start()
        self.addCleanup(files.stop)
        self.models = models.Models(self.dir)

    def get(self, content: bytes | Exception) -> dict:
        def fetch(file, folder):
            if isinstance(content, Exception):
                raise content
            path = file.path(folder)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        with mock.patch.object(models, "_fetch", fetch):
            self.assertTrue(self.models.download(["text"]))
            wait_for(lambda: not self.models.getting)
        return self.state()

    def state(self) -> dict:
        return next(s for s in self.models.states() if s["key"] == "text")

    def load(self):
        with mock.patch.dict(models.LOADERS, {"text": lambda folder, name, on_download: "loaded"}), self.models.use("text") as m:
            return m

    def test_the_right_file(self):
        self.assertEqual(self.state()["state"], "missing")
        self.assertEqual(self.get(self.right)["state"], "ready")
        self.assertEqual(self.load(), "loaded")

    def test_a_second_download_is_checked_too(self):
        self.get(self.right)
        self.file.path(self.dir).unlink()
        self.assertEqual(self.get(b"WEIGHTS" * 100)["state"], "error")
        self.assertFalse(self.models.there("text"))

    def test_the_program_does_not_stop_during_a_download(self):
        from gallery.session import Session

        go = threading.Event()
        self.addCleanup(go.set)
        session = Session(self.dir / "g.db")
        session.models = self.models
        self.assertFalse(session.busy)
        with mock.patch.object(models, "_fetch", lambda file, folder: go.wait(10)):
            self.models.download(["text"])
            self.assertTrue(session.busy)

    def test_no_internet_and_again(self):
        with self.assertLogs("gallery.models"):
            got = self.get(OSError("offline"))
        self.assertEqual(got["state"], "error")
        self.assertIn("интернет", got["message"])
        with self.assertRaises(ai.NoModel):
            self.load()
        self.assertEqual(self.get(self.right)["state"], "ready")

    def test_a_cut_file_is_not_there(self):
        self.get(self.right)
        self.file.path(self.dir).write_bytes(self.right[:50])
        self.assertEqual(self.state()["state"], "missing")
        with self.assertRaises(ai.NoModel):
            self.load()

    def test_a_wrong_file_of_the_right_size_is_never_loaded(self):
        wrong = b"x" * len(self.right)
        got = self.get(wrong)
        self.assertEqual((got["state"], self.file.path(self.dir).exists()), ("error", False))
        self.assertIn("повреден", got["message"])
        self.file.path(self.dir).write_bytes(wrong)  # changed on the disk, before the program starts
        self.models = models.Models(self.dir)
        with self.assertRaisesRegex(ai.NoModel, "повреден"):
            self.load()
        self.assertFalse(self.file.path(self.dir).exists())


class LetGoTest(unittest.TestCase):
    def test_an_idle_model_leaves_the_memory_and_a_borrowed_one_stays(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(models, "IDLE", 0.2):
            owner = models.Models(folder, given=fake_models.given())
            with owner.use("text"):
                time.sleep(0.5)
                self.assertTrue(owner.loaded("text"))
            wait_for(lambda: not owner.loaded("text"))
            with owner.use("text"):  # and comes back
                self.assertTrue(owner.loaded("text"))
            wait_for(lambda: not owner.loaded("text"))


class MeaningApiTest(ApiTest):
    """The same requests with models."""

    def setUp(self):
        super().setUp()
        self.session.models = self.models = models.Models(self.base / "models", given=fake_models.given())
        self.session.ranker.models = self.models
        Meaning.embed(self)
        for key in models.SEARCH:
            with self.models.use(key):
                pass

    def test_a_description(self):
        got = self.ask(q="bicycle папка:други", mode="meaning")
        self.assertEqual((got["mode"], got["sure"], got["without"], got["ready"]), ("meaning", 1, "", {"done": 4, "total": 4}))
        self.assertEqual((got["items"][0]["name"], got["items"][0]["why"]["how"]), ("scan2.jpg", "meaning"))

    def test_typing_begins(self):
        self.models._loaded.clear()
        self.assertEqual(self.post("/api/search/ready")["without"], "loading")
        wait_for(lambda: self.post("/api/search/ready")["without"] == "")
        db.set_settings(self.conn, {"meaning_enabled": "0"})
        self.models._loaded.clear()
        self.assertEqual(self.post("/api/search/ready")["without"], "off")
        self.assertEqual(self.models._loaded, {})

    def test_what_the_page_knows_about_the_models(self):
        got = self.get("/api/auto")
        self.assertEqual({m["key"]: m["state"] for m in got["models"]}, {"text": "ready", "english": "ready", "look": "ready", "reader": "missing"})
        self.assertEqual((got["search"], got["download"]), ({"ready": True, "texts": {"done": 4, "total": 4}}, None))

    def test_what_is_downloaded(self):
        asked = []
        db.set_settings(self.conn, {"ocr_enabled": "1"})
        self.models.download = lambda keys, then: asked.append(list(keys))
        self.post("/api/models/download")
        db.set_settings(self.conn, {"ocr_reader": "tesseract"})
        self.post("/api/models/download")
        db.set_settings(self.conn, {"ocr_reader": "ppocr", "meaning_enabled": "0"})
        self.post("/api/models/download")
        self.post("/api/models/download", keys=["text", "english"])
        self.assertEqual(asked, [[*models.SEARCH, "reader"], [*models.SEARCH], ["reader"], ["text", "english"]])
        for wrong in (["another"], "text", [["text"]]):
            with self.assertRaises(HTTPError):
                self.post("/api/models/download", keys=wrong)
        self.assertEqual(len(asked), 4)

    def test_the_settings(self):
        self.assertEqual({k: db.get_settings(self.conn)[k] for k in ("meaning_enabled", "ocr_reader")}, {"meaning_enabled": "1", "ocr_reader": "ppocr"})
        self.post("/api/settings", meaning_enabled="0", ocr_reader="tesseract")
        self.assertEqual(self.ask(q="bicycle", mode="meaning")["without"], "off")
        for wrong in ({"meaning_enabled": "yes"}, {"ocr_reader": "another"}):
            with self.assertRaises(HTTPError):
                self.post("/api/settings", **wrong)
        self.assertEqual({k: db.get_settings(self.conn)[k] for k in ("meaning_enabled", "ocr_reader")}, {"meaning_enabled": "0", "ocr_reader": "tesseract"})


if __name__ == "__main__":
    unittest.main()
