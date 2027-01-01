"""The search that puts the best first: ranking, filters, why something is found, the API. Invented images and texts, no model."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image

from gallery import db, ocr, ranker, words
from gallery.server import serve
from gallery.session import Session

# file -> (kind, text, tags)
SAMPLE = {
    "Вила 2023/лодка на брега.jpg": ("photo", "", ["море", "лодка"]),
    "Вила 2023/IMG_20230615_120000.jpg": ("photo", "", ["море"]),
    "Други/scan1.jpg": ("document", "ДОГОВОР ЗА НАЕМ НА ЛОДКА\nСключен на 05.03.2021 г. между Ана и Борис.\nЦена 1 250,00 лв.\nНаемателят се задължава да върне лодката.", ["договор"]),
    "Други/scan2.jpg": ("document", "Гаранционна карта за велосипед\nномер 77123456, 14 май 2020 г.\nСервизът не поема щети от лодка на багажника.", []),
    "Други/scan3.jpg": ("document", "Рецепта за кекс с орехи и мед\nторбички за подаръци", ["рецепта"]),
    "Други/scan4.jpg": ("other", "Покана за концерт, вход ..4 750.00.. места, 150.00лв.", []),
    "Други/scan5.jpg": ("document", "", []),
}


class Gallery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.pics, self.db = self.base / "Снимки", self.base / "g.db"
        self.conn = db.connect(self.db)
        self.addCleanup(self.conn.close)
        for n, name in enumerate(SAMPLE):
            self.picture(name, n)
        self.root = db.add_root(self.conn, str(self.pics))
        db.scan_root(self.conn, self.root)
        self.id = {Path(r["path"]).relative_to(self.pics).as_posix(): r["id"] for r in self.conn.execute("SELECT id, path FROM images")}
        for name, (kind, text, tags) in SAMPLE.items():
            with self.conn:
                self.conn.execute("UPDATE images SET kind = ?, kind_by = 'auto' WHERE id = ?", (kind, self.id[name]))
            if text:
                self.write(name, text)
            db.add_tags(self.conn, [self.id[name]], tags)
        self.ranker = ranker.Ranker()

    def picture(self, name, n):
        (self.pics / name).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (30 + n, 30), (n * 9, 80, 80)).save(self.pics / name)
        os.utime(self.pics / name, (1.6e9 + n, 1.6e9 + n))  # 2020; a later one is newer

    def write(self, name, text):
        with self.conn:
            self.conn.execute("INSERT INTO ocr(image_id, mtime, text, norm) VALUES (?, 0, ?, ?) ON CONFLICT(image_id) DO UPDATE SET (text, norm) = (excluded.text, excluded.norm)",
                              (self.id[name], text, ocr.normalize(text)))

    def show(self, query, **view):
        """(the names of the sure results, of the near ones)"""
        description, filters = db.split_query(query)
        ids, sure = self.ranker.rank(self.conn, description)[0].show(db.matching(self.conn, filters, **view))
        names = {i: Path(name).stem for name, i in self.id.items()}
        return [names[i] for i in ids[:sure]], [names[i] for i in ids[sure:]]

    def first(self, query):
        sure, near = self.show(query)
        return (sure + near)[0]


class RankTest(Gallery):
    def test_the_best_is_first_whatever_the_form_of_the_words(self):
        for query, right in (("къде е договорът за наема", "scan1"), ("наеми", "scan1"), ("гаранция на велосипеда", "scan2"), ("рецепти", "scan3"), ("торба", "scan3")):
            self.assertEqual(self.first(query), right, query)
        self.assertEqual(self.show("самолет"), ([], []))

    def test_dates_amounts_and_numbers_however_they_are_written(self):
        for query, right in (("5 март 2021", "scan1"), ("05/03/2021", "scan1"), ("1250 лв", "scan1"), ("1 250,00", "scan1"), ("4750 лева", "scan4"), ("150 лв", "scan4"),
                             ("123456", "scan2"), ("14.05.2020", "scan2")):
            self.assertEqual(self.first(query), right, query)

    def test_a_word_with_a_mistake_is_found_but_makes_nothing_sure(self):
        self.assertEqual(self.show("велосипед"), (["scan2"], []))
        self.assertEqual(self.show("велосипет"), ([], ["scan2"]))
        ranked, _ = self.ranker.rank(self.conn, "велосипет")
        self.assertEqual(ranker.corrected(self.conn, ranked, [self.id["Други/scan2.jpg"]]), [["велосипет", "велосипед"]])
        self.assertEqual(ranker.corrected(self.conn, self.ranker.rank(self.conn, "велосипед")[0], [1, 2]), [])

    def test_every_word_in_the_tags_or_the_path_is_sure(self):
        self.assertEqual(set(self.show("море")[0]), {"лодка на брега", "IMG_20230615_120000"})
        self.assertEqual(set(self.show("вила")[0]), {"лодка на брега", "IMG_20230615_120000"})
        self.assertIn("IMG_20230615_120000", self.show("0615")[0] + self.show("0615")[1])

    def test_an_amount_is_not_sure_because_its_digits_are_in_the_number_of_a_photo(self):
        sure, rest = self.show("15,20")  # the search for exact words looks for 15 and for 20
        self.assertEqual((sure, rest), ([], ["IMG_20230615_120000"]))
        db.add_tags(self.conn, [self.id["Други/scan5.jpg"]], ["маршрут 15"])
        self.assertEqual(self.show("маршрут 15"), (["scan5"], []))

    def test_filters_work_together_with_the_description(self):
        every = lambda q, **view: set(sum(self.show(q, **view), []))
        self.assertEqual(every("лодка"), {"лодка на брега", "scan1", "scan2"})
        self.assertEqual(every("лодка", kind="document"), {"scan1", "scan2"})
        self.assertEqual(every("лодка таг:договор"), {"scan1"})
        self.assertEqual(every("лодка папка:вила"), {"лодка на брега"})
        self.assertEqual(every("лодка -велосипед"), {"лодка на брега", "scan1"})
        self.assertEqual(every('лодка "под наем"'), set())
        self.assertEqual(every('лодка "за наем"'), {"scan1"})
        self.assertEqual(every("лодка година:2020", untagged=True), {"scan2"})
        self.assertEqual(every("лодка", folder=str(self.pics / "Вила 2023")), {"лодка на брега"})

    def test_near_ones_are_chosen_after_the_filters(self):
        """With more near results than are shown, the ones that the filter leaves must not be cut off by the others."""
        with self.conn:
            for n in range(500):
                i = self.conn.execute("INSERT INTO images(path, name, size, mtime, kind) VALUES (?, 'x', 1, ?, ?)",
                                      (f"{self.pics}/m/{n}.jpg", 1.7e9 + n, "document" if n == 0 else "other")).lastrowid
                if n < ranker.MOST + 20:
                    self.conn.execute("INSERT INTO ocr(image_id, mtime, text, norm) VALUES (?, 0, 'орехи орехи', 'орехи орехи')", (i,))
        ranked, _ = self.ranker.rank(self.conn, "орехи самолет")
        shown, sure = ranked.show(db.matching(self.conn))
        self.assertEqual((len(shown), sure), (ranker.MOST, 0))
        oldest = self.conn.execute("SELECT id FROM images WHERE path LIKE '%/m/0.jpg'").fetchone()[0]
        self.assertNotIn(oldest, shown)
        self.assertEqual(ranked.show(db.matching(self.conn, kind="document"))[0][:1], [oldest])

    def test_nothing_that_exact_search_finds_is_lost(self):
        asked = ["лодка", "лодката", "море", "вила", "вила 2023", "scan1", "scan", "IMG_20230615_120000", "0615", "договор наем", "договор за наем", "Ана", "77123456", "77",
                 "лв", "250", "1 250,00", "за", "на брега", "рецепта кекс", "карт", "4 750.00", "щети", "снимки", "jpg", "05.03.2021", "...", "други", "концерт, вход", "борис."]
        found = 0
        for query in asked:
            exact = {i["id"] for i in db.search(self.conn, query)["items"]}
            description, filters = db.split_query(query)
            shown = self.ranker.rank(self.conn, description)[0].show(db.matching(self.conn, filters))[0]
            self.assertLessEqual(exact, set(shown), query)
            self.assertEqual(len(shown), len(set(shown)))
            found += len(exact)
        self.assertGreater(found, 50)

    def test_the_newer_one_is_first_among_equals(self):
        self.assertEqual(self.show("море")[0], ["IMG_20230615_120000", "лодка на брега"])

    def test_strange_searches(self):
        for query in ("?", "договор?", '"лодка', "( ) *", "а" * 2000, "лодка " * 300, "NEAR(а б)", "лодка OR договор", "'; --", "ѝ", "date2021", "has:12", "-", "\U0001f6b2 колело"):
            self.show(query)


class ChangeTest(Gallery):
    """What is kept in memory follows the database, whoever writes there."""

    def test_new_texts_tags_paths_and_missing_files(self):
        self.assertEqual(self.show("пералня"), ([], []))
        self.write("Други/scan5.jpg", "Касова бележка за пералня")
        self.assertEqual(self.show("пералня"), (["scan5"], []))
        self.write("Други/scan5.jpg", "Касова бележка за хладилник")
        self.assertEqual(self.show("пералня"), ([], []))
        db.add_tags(self.conn, [self.id["Други/scan5.jpg"]], ["пералня"])
        self.assertEqual(self.show("пералня"), (["scan5"], []))
        db.rename_tag(self.conn, "пералня", "уред")
        self.assertEqual((self.show("пералня"), self.show("уред")), (([], []), (["scan5"], [])))
        (self.pics / "Други/scan5.jpg").unlink()
        db.scan_root(self.conn, self.root)
        self.assertEqual(self.show("хладилник"), ([], []))
        self.assertEqual(self.ranker.images(self.conn).words.images, len(SAMPLE) - 1)
        self.picture("Други/scan5.jpg", 6)
        db.scan_root(self.conn, self.root)
        self.assertEqual(self.show("хладилник"), (["scan5"], []))  # its words are back without reading the page again

    def test_a_deleted_image(self):
        with self.conn:
            self.conn.execute("DELETE FROM images WHERE id = ?", (self.id["Други/scan2.jpg"],))
        self.assertEqual(self.show("велосипед"), ([], []))

    def test_the_next_page_has_the_same_order_although_something_has_changed(self):
        first, _ = self.ranker.rank(self.conn, "лодка")
        self.write("Други/scan5.jpg", "лодка лодка лодка")
        self.assertIs(self.ranker.rank(self.conn, "лодка", name=first.name)[0], first)
        again, _ = self.ranker.rank(self.conn, "лодка", again=True, name=first.name)
        self.assertNotEqual(again.name, first.name)
        self.assertIs(self.ranker.rank(self.conn, "лодка", name=first.name)[0], first)
        self.assertEqual(self.ranker.rank(self.conn, "лодка", name="няма такъв")[0].name, again.name)

    def test_old_vectors_do_not_stay_in_the_memory(self):
        for n in range(6):
            self.write("Други/scan5.jpg", f"лодка {n}")
            self.ranker.rank(self.conn, "лодка")
        self.assertEqual(len(self.ranker._kept), ranker.STATES)
        self.assertEqual(self.show("лодка 5")[0][:1], ["scan5"])

    def test_a_search_waits_for_nobody_who_writes(self):
        self.show("лодка")
        other = db.connect(self.db)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE images SET missing = 0")
        began = time.monotonic()
        self.assertEqual(set(sum(self.show("лодка"), [])), {"лодка на брега", "scan1", "scan2"})
        self.assertLess(time.monotonic() - began, 0.25)
        other.rollback()
        self.write("Други/scan5.jpg", "Касова бележка за пералня")
        other.execute("BEGIN IMMEDIATE")
        with self.assertLogs("gallery.ranker"):
            self.assertEqual(self.show("пералня"), ([], ["scan5"]))  # not in the table yet, but it has the exact word
        self.assertLess(time.monotonic() - began, 5)
        other.rollback()
        self.assertEqual(self.show("пералня"), (["scan5"], []))
        self.assertEqual(self.conn.execute("PRAGMA busy_timeout").fetchone()[0], 30_000)

    def test_a_long_list_is_put_in_groups_at_once(self):
        images = ranker.Images()
        many = range(1, 10_001)
        ranked = ranker.Ranked(images, ranker.BY_WORDS, {}, {}, set(), {}, [], set(many), set(many), None)
        began = time.monotonic()
        self.assertEqual([len(x) if isinstance(x, list) else x for x in ranked.show(set(many))], [10_000, 10_000])
        ranked.named = set()
        self.assertEqual(ranked.show(set(many))[1], 0)
        self.assertLess(time.monotonic() - began, 1)

    def test_nothing_is_read_again_without_a_change(self):
        before = self.ranker.images(self.conn)
        self.assertIs(self.ranker.images(self.conn), before)
        self.assertIs(self.ranker.rank(self.conn, "лодка")[0], self.ranker.rank(self.conn, "лодка")[0])
        db.add_tags(self.conn, [self.id["Други/scan5.jpg"]], ["ново"])
        after = self.ranker.images(self.conn)
        self.assertIsNot(after, before)
        self.assertIs(after.paths, before.paths)  # only the tags were read
        self.assertIs(after.texts, before.texts)

    def test_new_rules_put_all_texts_in_the_table_again(self):
        self.assertEqual(words.fill(self.conn), 4)
        self.assertEqual(words.fill(self.conn), 0)
        old, words.VERSION = words.VERSION, "other"
        self.addCleanup(setattr, words, "VERSION", old)
        self.assertEqual(words.fill(self.conn, batch=3), 4)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT COUNT(*) FROM words")], [4])


class WhyTest(Gallery):
    def why(self, query, name):
        ranked, _ = self.ranker.rank(self.conn, db.split_query(query)[0])
        item = next(i for i in db.search(self.conn, among=[self.id[name]])["items"])
        why = ranker.reasons(self.conn, ranked, [item])[item["id"]]
        return why["how"], why["text"], [why["text"][a:b] for a, b in why["marks"]], why.get("at")

    def test_the_part_of_the_text(self):
        how, text, marks, at = self.why("наемите", "Други/scan1.jpg")
        self.assertEqual((how, marks), ("text", ["НАЕМ"]))
        whole = SAMPLE["Други/scan1.jpg"][1]
        self.assertEqual(text, " ".join(whole[slice(*at)].split()))
        self.assertLessEqual(len(text), ranker.SNIPPET)
        self.assertEqual(self.why("5 март 2021", "Други/scan1.jpg")[2], ["05.03.2021"])
        self.assertEqual(self.why("1250 лв", "Други/scan1.jpg")[2], ["1 250,00"])
        self.assertEqual(self.why("велосипет", "Други/scan2.jpg")[2], ["велосипед"])
        self.assertEqual(self.why("123456", "Други/scan2.jpg")[2], ["123456"])

    def test_where_most_of_the_words_are_together(self):
        self.write("Други/scan5.jpg", "Лодка.\n" + "Друг ред с думи.\n" * 20 + "Цената на лодка под наем е ниска.")
        self.assertEqual(self.why("наем лодка", "Други/scan5.jpg")[2], ["лодка", "наем"])

    def test_a_tag_a_file_and_a_folder(self):
        self.assertEqual(self.why("море", "Вила 2023/IMG_20230615_120000.jpg"), ("tag", "море", ["море"], None))
        self.assertEqual(self.why("брегове", "Вила 2023/лодка на брега.jpg"), ("name", "лодка на брега", ["брега"], None))
        self.assertEqual(self.why("вилата", "Вила 2023/IMG_20230615_120000.jpg"), ("folder", "Вила 2023", ["Вила"], None))
        self.assertEqual(self.why("0615", "Вила 2023/IMG_20230615_120000.jpg"), ("name", "IMG_20230615_120000", ["0615"], None))

    def test_letters_that_become_two(self):
        self.write("Други/scan5.jpg", "İİİ пералня")
        self.assertEqual(self.why("пералня", "Други/scan5.jpg")[2], ["пералня"])

    def test_every_result_has_a_reason(self):
        for query in ("лодка", "вила", "договор за наем", "на", "15", "scan", "карта велосипед"):
            ranked, _ = self.ranker.rank(self.conn, query)
            items = db.search(self.conn, among=ranked.show(db.matching(self.conn))[0])["items"]
            self.assertTrue(items, query)
            self.assertEqual(set(ranker.reasons(self.conn, ranked, items)), {i["id"] for i in items}, query)


class ApiTest(Gallery):
    def setUp(self):
        super().setUp()
        self.session = Session(self.db)
        self.httpd = serve(self.db, self.base / "thumbs", "127.0.0.1", 0, self.session)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.httpd.shutdown(), self.httpd.server_close()))

    def get(self, path, body=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{path}", headers={"Content-Type": "application/json"},
                                         data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(request) as r:
            return json.load(r)

    def post(self, path, **body):
        return self.get(path, body)

    def ask(self, **params):
        return self.get(f"/api/images?{urlencode(params)}")

    def test_a_description(self):
        got = self.ask(q="договор за наем таг:договор", mode="meaning")
        self.assertEqual((got["mode"], got["total"], got["sure"], got["without"], got["corrected"]), ("meaning", 1, 1, "model", []))
        self.assertEqual((got["items"][0]["name"], got["items"][0]["why"]["how"]), ("scan1.jpg", "text"))
        self.assertEqual(got["include"], ["договор", "за", "наем", "таг:договор"])
        self.assertEqual(len(got["marks"]), 2)  # without the word that says nothing

    def test_pages_of_one_list(self):
        whole = [i["id"] for i in self.ask(q="лодка", mode="meaning")["items"]]
        parts = [self.ask(q="лодка", mode="meaning", offset=n, limit=1) for n in range(len(whole))]
        self.assertEqual([p["items"][0]["id"] for p in parts], whole)
        self.assertEqual({(p["total"], p["sure"]) for p in parts}, {(len(whole), parts[0]["sure"])})

    def test_the_next_page_after_a_change(self):
        first = self.ask(q="лодка", mode="meaning", limit=1)
        whole = [i["id"] for i in self.ask(q="лодка", mode="meaning")["items"]]
        self.write("Други/scan5.jpg", "лодка лодка лодка")
        page = self.ask(q="лодка", mode="meaning", offset=1, order=first["order"])
        self.assertEqual((page["order"], [first["items"][0]["id"], *(i["id"] for i in page["items"])]), (first["order"], whole))
        self.assertNotEqual(self.ask(q="лодка", mode="meaning", offset=1, order="0123")["order"], first["order"])

    def test_without_the_new_mode_all_is_as_before(self):
        for q in ("лодка", "лодка -вила", "таг:море", ""):
            got = self.ask(q=q, sort="name")
            self.assertEqual([i["id"] for i in got["items"]], [i["id"] for i in db.search(self.conn, q, sort="name")["items"]])
            self.assertNotIn("sure", got)
            self.assertEqual(got["mode"], "exact" if "лодка" in q else "")

    def test_only_filters_are_no_description(self):
        for q in ("таг:море", '"за наем"', "-лодка", "???", "година:2020 -"):
            got = self.ask(q=q, mode="meaning")
            self.assertEqual((got["mode"], got["total"]), ("", db.search(self.conn, q)["total"]), q)

    def test_an_unknown_mode(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.ask(q="лодка", mode="друг")
        self.assertEqual(e.exception.code, 400)
        e.exception.close()


if __name__ == "__main__":
    unittest.main()
