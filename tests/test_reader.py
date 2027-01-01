"""Reading with PP-OCR: which images, what happens with the old text, with errors and with a stop. Invented texts, no model."""

import importlib.util
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fake_models  # noqa: E402
from gallery import db, kinds, models, ocr, reader  # noqa: E402

OLD = {"a.jpg": "стар текст", "b.jpg": "друг стар текст", "c.jpg": "", "d.jpg": "проверен текст"}
NEW = {"a.jpg": "Фактура за ток", "c.jpg": "Надпис на врата", "d.jpg": "не бива да се чете", "e.jpg": "Нов документ"}


class ReaderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.pics = base / "pics"
        self.pics.mkdir()
        for n, name in enumerate((*OLD, "e.jpg")):
            Image.new("RGB", (32 + n, 32), "white").save(self.pics / name)
        self.conn = db.connect(base / "g.db")
        self.addCleanup(self.conn.close)
        db.scan_root(self.conn, db.add_root(self.conn, str(self.pics)))
        self.id = {r["name"]: r["id"] for r in self.conn.execute("SELECT id, name FROM images")}
        db.set_settings(self.conn, {"ocr_enabled": "1", "text_learn_enabled": "0"})
        with self.conn:
            self.conn.execute("UPDATE images SET kind = 'photo'")
            self.conn.execute("UPDATE images SET kind = 'document' WHERE name = 'e.jpg'")
            self.conn.executemany("INSERT INTO ocr(image_id, mtime, text, norm) SELECT id, mtime, ?, ? FROM images WHERE name = ?",  # as before version 4
                                  [(text, text, name) for name, text in OLD.items()])
        ocr.save_text(self.conn, self.id["d.jpg"], OLD["d.jpg"], True)
        self.pages = fake_models.Reader(dict(NEW))
        self.models = models.Models(base / "models", given={"reader": lambda: self.pages})
        tesseract = mock.patch.object(ocr, "available", return_value=(True, ""))
        self.available = tesseract.start()
        self.addCleanup(tesseract.stop)
        read = mock.patch.object(ocr, "read_text", return_value="от Tesseract")
        self.tesseract = read.start()
        self.addCleanup(read.stop)

    def run_all(self, **more):
        return ocr.run_pending(self.conn, models=self.models, **more)

    def rows(self):
        return {r[0]: tuple(r[1:]) for r in self.conn.execute("SELECT i.name, o.text, o.reader, o.tried FROM ocr o JOIN images i ON i.id = o.image_id")}

    def waiting(self):
        return ocr.status(self.conn, models=self.models)["pending"]

    def test_everything_that_tesseract_has_read_is_read_again_once(self):
        self.assertEqual(self.waiting(), 4)  # also the photos, which are not in the scope for new ones
        self.assertEqual(self.run_all(), 4)
        me = (reader.NAME, reader.NAME)
        got = self.rows()
        self.assertEqual({k: got[k] for k in "a.jpg b.jpg c.jpg e.jpg".split()},
                         {"a.jpg": (NEW["a.jpg"], *me), "b.jpg": ("", *me), "c.jpg": (NEW["c.jpg"], *me), "e.jpg": (NEW["e.jpg"], *me)})
        self.assertEqual(got["d.jpg"][:2], (OLD["d.jpg"], "file"))
        self.assertEqual((self.run_all(), self.waiting(), len(self.pages.asked)), (0, 0, 4))
        self.tesseract.assert_not_called()
        self.assertEqual(ocr.text_of(self.conn, self.id["a.jpg"])["reader"], reader.NAME)

    def test_only_when_reading_is_on_and_this_reader_is_wanted_and_there(self):
        for off in ({"ocr_enabled": "0"}, {"ocr_reader": "tesseract"}):
            with self.subTest(off):
                db.set_settings(self.conn, {"ocr_enabled": "1", "ocr_reader": "ppocr", **off})
                self.assertEqual(self.waiting(), 0 if "ocr_enabled" in off else 1)
        self.run_all()
        self.assertEqual((self.rows()["e.jpg"][1], self.pages.asked), ("tesseract", []))
        db.set_settings(self.conn, {"ocr_reader": "ppocr"})
        self.models.given.clear()
        self.assertEqual((self.waiting(), ocr.chosen(db.get_settings(self.conn), self.models)), (0, "tesseract"))
        self.available.return_value = (False, "няма")
        self.assertEqual(ocr.status(self.conn, models=self.models)["available"], False)

    def test_on_request_also_when_reading_is_off(self):
        db.set_settings(self.conn, {"ocr_enabled": "0"})
        ocr.request(self.conn, [self.id["a.jpg"]])
        self.assertEqual((self.run_all(), self.pages.asked), (1, [str(self.pics / "a.jpg")]))

    def test_a_missing_file_waits_and_a_broken_one_is_tried_once(self):
        (self.pics / "a.jpg").unlink()
        self.pages.texts.update({"b.jpg": OSError("broken"), "c.jpg": RuntimeError("bad"), "e.jpg": OSError("broken")})
        with self.assertLogs("gallery.ocr"):
            self.run_all()
        got = self.rows()
        self.assertEqual(got["a.jpg"], (OLD["a.jpg"], "", ""))
        self.assertEqual(got["b.jpg"], (OLD["b.jpg"], "", reader.NAME))  # the old text stays
        self.assertEqual(got["c.jpg"], ("от Tesseract", "tesseract", reader.NAME))  # there was none
        self.assertEqual(got["e.jpg"], ("от Tesseract", "tesseract", reader.NAME))
        self.assertEqual(self.waiting(), 1)
        self.available.return_value = (False, "")
        ocr.request(self.conn, [self.id["e.jpg"]])
        with self.assertLogs("gallery.ocr"):
            self.run_all()
        self.assertEqual(self.rows()["e.jpg"][0], "от Tesseract")

    def test_a_reader_that_does_not_load_leaves_the_work_to_tesseract(self):
        self.models.given["reader"] = mock.Mock(side_effect=ValueError("no memory"))
        with self.assertLogs("gallery.ocr"):
            self.assertEqual(self.run_all(), 1)  # the new image; the old texts stay
        self.assertEqual((self.rows()["e.jpg"][1], self.rows()["a.jpg"][0]), ("tesseract", OLD["a.jpg"]))
        self.assertIn("no memory", self.models.states()[-1]["message"])

    def test_a_stop_keeps_what_is_read_and_goes_on_later(self):
        stop = threading.Event()
        real = self.pages.read
        self.pages.read = lambda path, rotation: (len(self.pages.asked) == 1 and stop.set()) or real(path, rotation)
        self.assertEqual(self.run_all(stop=stop), 2)
        self.assertEqual(self.waiting(), 2)
        self.assertEqual(self.run_all(), 2)
        self.assertEqual(len(set(self.pages.asked)), len(self.pages.asked))

    def test_a_text_corrected_while_the_pages_wait_stays(self):
        real = self.pages.read

        def read(path, rotation):
            if not self.pages.asked:  # the first page is being read, and the user corrects this one and the third
                ocr.save_text(self.conn, self.id["a.jpg"], "Поправено", True)
                ocr.save_text(self.conn, self.id["c.jpg"], "И това е поправено", True)
            return real(path, rotation)

        self.pages.read = read
        self.run_all()
        got = self.rows()
        self.assertEqual((got["a.jpg"][:2], got["c.jpg"][:2]), (("Поправено", "file"), ("И това е поправено", "file")))
        self.assertNotIn(str(self.pics / "c.jpg"), self.pages.asked)
        self.assertEqual(self.waiting(), 0)

    def test_a_page_turned_while_it_waits_or_is_read(self):
        real, turned = self.pages.read, []

        def read(path, rotation):
            if not turned:
                turned.append(db.rotate(self.conn, [self.id["a.jpg"], self.id["c.jpg"], self.id["e.jpg"]], 90))
            seen.append((Path(path).name, rotation))
            return real(path, rotation)

        seen, self.pages.read = [], read
        self.run_all()
        self.assertEqual(seen[0], ("a.jpg", 0))
        self.assertEqual(sorted(seen[1:]), [("a.jpg", 90), ("b.jpg", 0), ("c.jpg", 90), ("e.jpg", 90)])
        self.assertEqual(self.waiting(), 0)

    def test_switched_off_while_reading(self):
        real = self.pages.read
        self.pages.read = lambda path, rotation: db.set_settings(self.conn, {"ocr_enabled": "0"}) or real(path, rotation)
        self.assertEqual((self.run_all(), len(self.pages.asked)), (1, 1))

    def test_it_reads_more_so_it_takes_more_to_be_a_document(self):
        unsure, between = [21, 20, 10], [22, 10, 23]
        for look, text, before, now in ((None, 150, "document", "photo"), (unsure, 150, "document", "photo"), (unsure, 250, "document", "document"),
                                        (between, 500, "document", "other"), (between, 800, "document", "document")):
            self.assertEqual((kinds.decide(look, text), kinds.decide(look, text, "tesseract"), kinds.decide(look, text, reader.NAME)), (before, before, now), (look, text))


class PageTest(unittest.TestCase):
    """What is done with the answers of the library."""

    @staticmethod
    def reader(*answers):
        one = reader.PageReader.__new__(reader.PageReader)
        given = iter(answers)
        one.seen = []
        one.engine = lambda im: one.seen.append(im.shape[:2]) or next(given)
        return one

    @staticmethod
    def found(*lines, sure=0.9, wide=True):
        box = np.array([[0, 0], [90, 0], [90, 10], [0, 10]] if wide else [[0, 0], [10, 0], [10, 90], [0, 90]], float)
        return SimpleNamespace(txts=lines, scores=[sure] * len(lines), boxes=np.array([box] * len(lines)) if lines else None)

    def test_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            file = f"{folder}/a.png"
            Image.new("RGB", (60, 40)).save(file)
            one = self.reader(self.found("Първи ред", "втори ред"))
            self.assertEqual((one.read(file), one.seen), ("Първи ред\nвтори ред", [(40, 60)]))
            self.assertEqual(self.reader(self.found()).read(file), "")
            on_its_side = self.reader(self.found("и1н", wide=False), self.found("обърнато", sure=0.3), self.found("изправено", sure=0.9))
            self.assertEqual((on_its_side.read(file), on_its_side.seen), ("изправено", [(40, 60), (60, 40), (60, 40)]))
            turned = self.reader(self.found("ред"))
            turned.read(file, 90)
            self.assertEqual(turned.seen, [(60, 40)])
            Path(file).write_bytes(b"x")
            with self.assertRaises(OSError):
                self.reader().read(file)

    @unittest.skipUnless(importlib.util.find_spec("rapidocr"), "no rapidocr")
    def test_a_page_without_text_writes_nothing_in_the_terminal(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch("rapidocr.RapidOCR") as engine:
            known = Path(tmp) / "inference.yml"
            known.write_text("PostProcess:\n  character_dict: [а, б]\n", "utf-8")
            reader.PageReader(Path("lines.onnx"), Path("letters.onnx"), known, Path(tmp) / "characters.txt")
        level = engine.call_args.kwargs["params"]["Global.log_level"].upper()
        self.assertGreater(getattr(logging, level), logging.WARNING)  # the library warns of every page on which it finds no lines

    def test_letters_that_only_look_right(self):
        for read, right in (("Дoгoвoр", "Договор"), ("MATEMATИKA", "МАТЕМАТИКА"), ("сьщо", "също"), ("шофьор", "шофьор"),
                            ("invoice No 5", "invoice No 5"), ("ёлка", "елка"), ("ШОФЬОР", "ШОФЬОР")):
            self.assertEqual(reader.bulgarian_letters(read), right)


if __name__ == "__main__":
    unittest.main()
