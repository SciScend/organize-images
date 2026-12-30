"""The trial reader of text, with an invented page and an invented model."""

import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import reader_trials as trials  # noqa: E402

LYING, STANDING = np.array([[0, 0], [90, 0], [90, 10], [0, 10]]), np.array([[0, 0], [10, 0], [10, 90], [0, 90]])


def model(*pages: tuple):
    """Answers with the next page every time: (box, line, how sure), ..."""
    return mock.Mock(side_effect=[SimpleNamespace(boxes=np.array([b for b, _, _ in page]) if page else None, txts=tuple(t for _, t, _ in page) or None,
                                                  scores=tuple(s for _, _, s in page) or None) for page in pages])


class ReadTest(unittest.TestCase):
    page = Image.new("L", (40, 20), 255)

    def test_a_page_that_is_the_right_way_up_is_read_once(self):
        engine = model([(LYING, "наем за лодка", 0.9), (STANDING, "печат", 0.9), (LYING, "12,50", 0.8)])
        self.assertEqual("наем за лодка\nпечат\n12,50", trials.read(engine, self.page))
        self.assertEqual(1, engine.call_count)

    def test_a_page_on_its_side_is_turned_to_where_most_letters_are_sure(self):
        engine = model([(STANDING, "ншщ", 0.9), (STANDING, "мж 1234567890", 0.9)], [(LYING, "неем зе лодке", 0.5)], [(LYING, "наем за лодка", 0.9)])
        self.assertEqual("наем за лодка", trials.read(engine, self.page))
        self.assertEqual([(20, 40, 3), (40, 20, 3), (40, 20, 3)], [call.args[0].shape for call in engine.call_args_list])

    def test_a_page_without_text(self):
        self.assertEqual("", trials.read(model([]), self.page))

    def test_the_page_is_turned_as_the_user_sees_it_and_made_smaller(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "page.jpg"
            exif = Image.Exif()
            exif[0x0112] = 6  # the camera was turned
            Image.new("RGB", (4000, 1000), "white").save(path, exif=exif)
            self.assertEqual(("L", (500, 2000)), ((im := trials.open_page(path)).mode, im.size))
            self.assertEqual((2000, 500), trials.open_page(path, 90).size)


class ImagesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        (self.data / "corpus" / "models").mkdir(parents=True)
        (self.data / "pages.tsv").write_text("image\tpart\thow\n2\tdev\tprint\n", "utf-8")
        with contextlib.closing(sqlite3.connect(self.data / "corpus" / "gallery.db")) as conn, conn:
            conn.executescript("CREATE TABLE images(id INTEGER PRIMARY KEY, path, rotation); CREATE TABLE ocr(image_id, text, file_mtime);")
            for i, checked in ((1, None), (2, 5), (3, 5), (4, None)):  # 5 has no text at all
                Image.new("RGB", (60, 30), "white").save(self.data / f"{i}.png")
                conn.execute("INSERT INTO images VALUES (?, ?, 0)", (i, str(self.data / f"{i}.png")))
                conn.execute("INSERT INTO ocr VALUES (?, '', ?)", (i, checked))

    def run_main(self, *args: str) -> dict[str, str]:
        engine = mock.Mock(return_value=SimpleNamespace(boxes=np.array([LYING]), txts=("текст",), scores=(0.9,)))
        with mock.patch.object(trials, "load", return_value=engine), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, trials.main(["--data", str(self.data), *args]))
        return {f.name: f.read_text("utf-8") for f in (self.data / "cache" / "ocr").glob("*/*.txt")}

    def test_a_text_that_was_checked_is_read_only_for_the_measuring(self):
        self.assertEqual({1, 2, 4}, set(trials.to_read(self.data)))

    def test_what_was_read_before_stays(self):
        self.assertEqual({"4.txt": "текст"}, self.run_main("4"))
        (self.data / "cache" / "ocr" / "recipe" / "4.txt").write_text("отпреди", "utf-8")
        self.assertEqual({"1.txt": "текст", "2.txt": "текст", "4.txt": "отпреди"}, self.run_main())

    def test_an_image_that_is_not_in_the_set(self):
        with self.assertRaises(SystemExit):
            self.run_main("3")


if __name__ == "__main__":
    unittest.main()
