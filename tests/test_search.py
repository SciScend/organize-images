"""Search: whole words in Bulgarian, and where to look."""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from gallery import db, ocr


class PatternTest(unittest.TestCase):
    def test_forms_of_a_word(self):
        for term, tag in [("вилата", "вила"), ("вилата", "вили"), ("вила", "вилите"), ("вил", "вила"), ("къща", "стара къща"),
                          ("ток", "токът"), ("данъци", "данък"), ("данъците", "данък"), ("данък", "данъци"), ("данък", "данъците"),
                          ("градове", "град"), ("новата", "новият"), ("cars", "car"), ("стара къщата", "стара къща"),
                          ("снабдяване", "водоснабдяване"), ("море", "черно-море"), ("море", "черно_море")]:
            self.assertTrue(db.term_matches_tag(term, tag), (term, tag))

    def test_other_words(self):
        for term, tag in [("вилата", "цивилен"), ("вилата", "вилица"), ("ток", "поток"), ("ток", "източник"), ("колан", "кола"),
                          ("улици", "улика"), ("къща", "стара"), ("маса", "масло")]:
            self.assertFalse(db.term_matches_tag(term, tag), (term, tag))

    def test_signs_are_not_special(self):
        for term in ("a.c", "c++", "(1)", "[x", "50%", "a\\b", "x^2", "a|b", "$5", "a{2}", "a/b", "?"):
            self.assertTrue(db.term_matches_tag(term, f"тук {term}"), term)
        self.assertFalse(db.term_matches_tag("a.c", "abc"))

    def test_query_fields(self):
        self.assertEqual(db.parse_query('таг:вила -папка:"стара къща" Година:2023 море -"а б" друго:нещо'),
                         ([("таг", "вила"), ("година", "2023"), ("", "море"), ("", "друго:нещо")], [("папка", "стара къща"), ("", "а б")]))
        self.assertEqual(db.parse_query("таг: вила"), ([("", "таг:"), ("", "вила")], []))

    def test_query_fields_in_english(self):
        self.assertEqual(db.parse_query('tag:вила -folder:"стара къща" Year:2023 море hashtag:x tags:y'),
                         ([("таг", "вила"), ("година", "2023"), ("", "море"), ("", "hashtag:x"), ("", "tags:y")], [("папка", "стара къща")]))
        self.assertEqual(db.split_query('red car tag:"вила" year:2023'), ("red car", 'tag:"вила" year:2023'))


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "снимки"
        for n, name in enumerate(["Вила 2023/IMG_20230615_120000.jpg", "Други/DSC01234.jpg", "Други/вила.jpg", "Други/писмо.jpg"]):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (20, 20 + n)).save(root / name)
            os.utime(root / name, (1.6e9, 1.6e9))  # 2020
        self.conn = db.connect(Path(self.tmp.name) / "g.db")
        self.addCleanup(self.conn.close)
        db.scan_root(self.conn, str(root))
        self.id = {r["name"]: r["id"] for r in self.conn.execute("SELECT id, name FROM images")}

    def names(self, q, **kw):
        return {i["name"] for i in db.search(self.conn, q, **kw)["items"]}

    def text(self, name, text):
        self.conn.execute("INSERT INTO ocr(image_id, text, norm, mtime) VALUES (?, ?, ?, 0)", (self.id[name], text, ocr.normalize(text)))

    def test_text_from_the_start_of_a_word(self):
        self.text("писмо.jpg", "Цивилен договор\nпоток, източник")
        self.text("DSC01234.jpg", "Сметка за\nтока")
        self.assertNotIn("писмо.jpg", self.names("вилата"))
        self.assertEqual(self.names("ток"), {"DSC01234.jpg"})
        self.assertEqual(self.names("договорът"), {"писмо.jpg"})
        self.assertEqual(self.names('"цивилен договор"'), {"писмо.jpg"})
        self.assertEqual(self.names("-ток -вила"), {"писмо.jpg"})

    def test_file_names(self):
        self.assertEqual(self.names("1234"), {"DSC01234.jpg"})
        self.assertEqual(self.names("0615"), {"IMG_20230615_120000.jpg"})
        self.assertEqual(self.names("1_3"), set())  # not a wildcard
        self.assertEqual(self.names("%"), set())

    def test_only_tags_folders_or_a_year(self):
        db.add_tags(self.conn, [self.id["писмо.jpg"]], ["вила", "стара къща"])
        self.assertEqual(self.names("вила"), {"IMG_20230615_120000.jpg", "вила.jpg", "писмо.jpg"})
        self.assertEqual(self.names("таг:вилата"), {"писмо.jpg"})
        self.assertEqual(self.names('таг:"стара къща"'), {"писмо.jpg"})
        self.assertEqual(self.names("папка:вила"), {"IMG_20230615_120000.jpg"})
        self.assertEqual(self.names("вила -папка:вила"), {"вила.jpg", "писмо.jpg"})
        self.assertEqual(self.names("година:2023"), {"IMG_20230615_120000.jpg"})
        self.assertEqual(self.names("вила година:2020"), {"вила.jpg", "писмо.jpg"})
        self.assertEqual(self.names("година:никоя"), set())

    def test_marks_are_for_plain_words_only(self):
        found = db.search(self.conn, "вилата -баня таг:море (1)")
        self.assertEqual(len(found["marks"]), 2)
        self.assertEqual(found["include"], ["вилата", "таг:море", "(1)"])
        # the same expression as the search, in JavaScript's words
        python = re.compile(found["marks"][0].replace(r"\p{L}", r"[^\W\d_]"))
        self.assertEqual(python.findall("вила вили цивилен вилица"), ["вила", "вили"])


if __name__ == "__main__":
    unittest.main()
