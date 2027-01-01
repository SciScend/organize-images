"""The user's work is not lost: old databases, copies, going back, export, undo, the local server."""

import csv
import http.client
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import numpy as np
from PIL import Image

from gallery import __main__ as program
from gallery import ai, autotag, backup, db, ocr, verify
from gallery.server import serve
from gallery.session import Session

OLD = Path(__file__).with_name("old-schema.sql")  # written by the code before the first schema number


def make_img(path: Path, color="red", size=(64, 48), **kw):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, **kw)


def dump(conn):
    return "\n".join(conn.iterdump())


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.db = self.base / "gallery.db"

    def conn(self):
        c = db.connect(self.db)
        self.addCleanup(c.close)
        return c

    def old_database(self):
        c = sqlite3.connect(self.db)
        c.executescript(OLD.read_text("utf-8"))
        before = dump(c)
        c.close()
        return before

    def photos(self, *names):
        self.pics = self.base / "pics"
        for i, n in enumerate(names):
            make_img(self.pics / n, (i * 20, 90, 30), (60 + i, 40))
        c = self.conn()
        db.scan_root(c, db.add_root(c, str(self.pics)))
        return c

    def id_of(self, c, name):
        return c.execute("SELECT id FROM images WHERE name = ?", (name,)).fetchone()[0]


class OldDatabaseTest(Base):
    def test_all_data_is_there_after_the_update(self):
        self.old_database()
        c = self.conn()
        rows = lambda sql: [tuple(r) for r in c.execute(sql)]
        self.assertEqual(rows("SELECT id, path, rotation, missing FROM images"), [
            (1, "/sample/pics/vila.jpg", 0, 0), (2, "/sample/pics/kuche.jpg", 90, 0), (3, "/sample/pics/smetka1.jpg", 0, 0),
            (4, "/sample/pics/smetka2.jpg", 0, 0), (5, "/sample/pics/IMG_20230615_123456.jpg", 0, 0), (6, "/sample/pics/gone.jpg", 0, 1)])
        # every tag, with its confirmation; the two spellings of one tag are together
        self.assertEqual(rows("SELECT it.image_id, t.name, it.source, it.was FROM image_tags it JOIN tags t ON t.id = it.tag_id ORDER BY 1, 2"), [
            (1, "голяма вила", "manual", None), (1, "море", "auto", None), (1, "стара къща", "manual", None),
            (2, "куче", "manual", "auto"), (2, "стара къща", "manual", None),
            (3, "стара къща", "manual", None), (3, "стара сметка", "text", None), (3, "ток", "manual", None),
            (4, "папка", "folder", None), (4, "ток", "manual", None), (6, "липсва", "manual", None)])
        self.assertEqual(rows("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id ORDER BY 1"),
                         [(3, "голяма вила"), (4, "вода")])
        self.assertEqual(rows("SELECT words, tag FROM text_rules ORDER BY id"), [("ЕВН, електроенергия", "ток"), ("сметка", "стара сметка")])
        self.assertEqual(rows("SELECT tag, prompt, enabled FROM vocab ORDER BY tag"), [
            ("бойлер", "a photo of my own boiler", 0), ("куче", "a photo of a dog", 1), ("море", "a photo of the sea", 1)])
        self.assertEqual(rows("SELECT image_id, text, norm, file_mtime, review FROM ocr"), [
            (3, "Сметка за ТОК", "сметка за ток", 5.0, 1), (4, "Сметка за вода", "сметка за вода", None, 0)])
        self.assertEqual(rows("SELECT COUNT(*) FROM embeddings") + rows("SELECT image_id FROM ocr_requests") + rows("SELECT path FROM roots"),
                         [(1,), (1,), ("/sample/pics",)])
        s = db.get_settings(c)
        self.assertEqual((s["max_auto_tags"], s["ocr_enabled"], s["ocr_tags"]), ("8", "1", "документ, договор"))
        # new things begin with a value that changes nothing
        self.assertEqual(set(rows("SELECT kind, kind_by FROM images")), {("photo", "")})

    def test_the_last_folder_becomes_the_choice(self):
        self.old_database()
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO settings VALUES ('last_folder', '/sample/pics')")
        c.commit()
        c.close()
        c = self.conn()
        self.assertEqual(db.last_folders(c), ["/sample/pics"])
        self.assertIsNone(c.execute("SELECT 1 FROM settings WHERE key = 'last_folder'").fetchone())
        # which folders are open is no work of the user, so it asks for no new safety copy
        before = backup.fingerprint(c)
        db.set_last_folders(c, ["/a", "/b"])
        self.assertEqual(backup.fingerprint(c), before)

    def test_the_copy_next_to_it_is_the_old_database(self):
        before = self.old_database()
        self.conn()
        copies = list(self.base.glob("gallery-*-update.db"))
        self.assertEqual(len(copies), 1)
        old = sqlite3.connect(copies[0])
        self.addCleanup(old.close)
        self.assertEqual(dump(old), before)

    def test_updating_twice_changes_nothing(self):
        self.old_database()
        c = self.conn()
        after = dump(c)
        self.assertEqual(dump(self.conn()), after)
        c.execute("PRAGMA user_version = 0")  # as if the last step had been cut off
        self.assertEqual(dump(self.conn()), after)

    def test_without_a_copy_nothing_is_changed(self):
        before = self.old_database()
        with mock.patch.object(backup, "_copy", side_effect=OSError(28, "No space left")), self.assertRaises(OSError):
            db.connect(self.db)
        c = sqlite3.connect(self.db)
        self.addCleanup(c.close)
        self.assertEqual(dump(c), before)

    def test_a_failed_update_leaves_the_old_database(self):
        before = self.old_database()
        with mock.patch.object(db, "_rename", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            db.connect(self.db)
        c = sqlite3.connect(self.db)
        self.addCleanup(c.close)
        self.assertEqual((dump(c), db._version(c)), (before, 0))

    def test_many_connections_at_once_make_one_copy(self):
        self.old_database()
        errors = []

        def go():
            try:
                db.connect(self.db).close()
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((errors, len(list(self.base.glob("*-update.db")))), ([], 1))

    def test_a_new_database_has_no_copy(self):
        self.conn()
        self.assertEqual(list(self.base.glob("*-update.db")), [])


class BackupTest(Base):
    def test_a_copy_at_the_start_only_when_the_work_changed(self):
        self.assertIsNone(backup.at_start(self.conn(), self.db))  # an empty gallery
        c = self.photos("a.jpg", "b.jpg")
        a = self.id_of(c, "a.jpg")
        db.add_tags(c, [a], ["вила"])
        copy = backup.at_start(c, self.db)
        other = sqlite3.connect(copy)
        self.addCleanup(other.close)
        self.assertEqual(other.execute("SELECT COUNT(*) FROM image_tags").fetchone()[0], 1)
        self.assertEqual(other.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertIsNone(backup.at_start(c, self.db))
        with c:  # a suggestion is not the user's work
            c.execute("INSERT INTO image_tags(image_id, tag_id, source) VALUES (?, ?, 'auto')", (a, db._tag_id(c, "море")))
        self.assertIsNone(backup.at_start(c, self.db))
        db.confirm_auto(c, [a], ["море"])
        self.assertIsNotNone(backup.at_start(c, self.db))
        copy.unlink()
        self.assertEqual(len(backup.copies(self.db)), 1)

    def test_old_automatic_copies_go_and_the_others_stay(self):
        c = self.photos("a.jpg")
        where = backup.folder(self.db)
        where.mkdir()
        for day in range(1, 21):
            for hour in (9, 18):
                (where / f"gallery-202501{day:02}-{hour:02}0000-auto.db").write_bytes(b"")
        for reason in ("hand", "update"):
            (where / f"gallery-20240101-000000-{reason}.db").write_bytes(b"")
        (where / "моя.db").write_bytes(b"")
        backup.make(c, self.db, "auto")
        left = sorted(p.name for p in where.glob("gallery-2025*-auto.db"))
        self.assertEqual(len([n for n in left if "-180000-" in n]), 13)  # with the new one, 14 days
        self.assertEqual([n for n in left if "-090000-" in n], [f"gallery-202501{d}-090000-auto.db" for d in (18, 19, 20)])
        self.assertEqual(len([*where.glob("*-hand.db"), *where.glob("*-update.db"), where / "моя.db"]), 3)

    def test_the_program_makes_the_copy_and_says_when_it_cannot(self):
        c = self.photos("a.jpg")
        db.add_tags(c, [1], ["вила"])
        self.assertEqual(program._safety_copy(c, self.db), "")
        self.assertEqual([x["reason"] for x in backup.copies(self.db)], ["auto"])
        with mock.patch.object(backup, "at_start", side_effect=OSError(28, "Няма място", "x")), mock.patch("gallery.window.log"), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertIn("Няма място", program._safety_copy(c, self.db))

    def test_going_back(self):
        c = self.photos("a.jpg", "b.jpg")
        a, b = self.id_of(c, "a.jpg"), self.id_of(c, "b.jpg")
        db.add_tags(c, [a, b], ["вила"])
        copy = backup.make(c, self.db)
        db.delete_tag(c, "вила")
        db.add_tags(c, [a], ["грешка"])
        saved = backup.restore(self.db, copy.name)
        self.assertEqual(db.tag_counts(self.conn()), [{"name": "вила", "count": 2, "auto": 0}])
        # and forward again
        backup.restore(self.db, saved.name)
        self.assertEqual([t["name"] for t in db.tag_counts(self.conn())], ["грешка"])
        for bad in ("../gallery.db", "няма.db", ""):
            with self.assertRaises(ValueError):
                backup.restore(self.db, bad)

    def test_going_back_to_an_old_schema(self):
        self.old_database()
        c = self.conn()
        db.delete_tag(c, "ток")
        old = next(self.base.glob("*-update.db"))
        backup.restore(self.db, old.name)
        c = self.conn()
        self.assertEqual(db._version(c), db.VERSION)
        self.assertIn({"name": "ток", "count": 2, "auto": 0}, db.tag_counts(c))
        self.assertEqual(len(list(self.base.glob("*-update.db"))), 1)

    def test_a_running_worker_stands_still_for_it(self):
        c = self.photos("a.jpg")
        copy = backup.make(c, self.db)
        started, seen = threading.Event(), []

        def slow(conn, model, progress, stop, folder, give_way):
            started.set()
            stop.wait(10)
            time.sleep(.1)
            seen.append("done")
            return 0

        with (mock.patch("gallery.ai.get_model", return_value=mock.MagicMock()), mock.patch("gallery.ai.available", return_value=(True, "")),
              mock.patch.object(autotag, "embed_pending", slow), mock.patch.object(autotag, "retag", return_value={"auto": 0, "text": 0, "file": 0}),
              mock.patch.object(autotag, "pending", return_value=["a photo"]), mock.patch("gallery.kinds.classify")):
            tagger = autotag.AutoTagger(self.db, self.base).start()
            self.addCleanup(tagger.stop)
            session = Session(self.db, tagger)
            tagger.request()
            self.assertTrue(started.wait(10))
            with mock.patch.object(backup, "restore", side_effect=lambda *a: seen.append("restore")):
                session.restore(copy.name)
        self.assertEqual(seen[:2], ["done", "restore"])

    def test_export(self):
        c = self.photos("a.jpg", "b.jpg")
        a, b = self.id_of(c, "a.jpg"), self.id_of(c, "b.jpg")
        db.add_tags(c, [a, b], ["вила", "море"])
        db.remove_tags(c, [b], ["море"])
        ocr.set_rule(c, "ЕВН", "ток")
        ocr.save_text(c, a, "Поправен текст", True)
        z = zipfile.ZipFile(io.BytesIO(backup.export(c)))
        rows = list(csv.reader(io.StringIO(z.read("tags.csv").decode("utf-8-sig"))))[1:]
        self.assertEqual(len(rows), c.execute("SELECT COUNT(*) FROM image_tags").fetchone()[0])
        self.assertIn([str(self.pics / "b.jpg"), "вила", "manual"], rows)
        data = json.loads(z.read("gallery.json"))
        self.assertEqual([(i["tags"], i["removed_tags"]) for i in data["images"]], [(["вила", "море"], []), (["вила"], ["море"])])
        self.assertEqual(data["rules"][0]["tag"], "ток")
        self.assertIn("Поправен текст", next(z.read(n).decode() for n in z.namelist() if n.startswith("texts/")))

    def test_new_data_is_outside_the_program(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.base)}):
            os.environ.pop("GALLERY_DATA", None)
            root = self.base / "program"
            root.mkdir()
            self.assertEqual(program.default_data(root), self.base / ".local/share/organize-images/data")
            (root / "data").mkdir()  # as before
            self.assertEqual(program.default_data(root), root / "data")
            with mock.patch.dict(os.environ, {"GALLERY_DATA": "/elsewhere"}):
                self.assertEqual(program.default_data(root), Path("/elsewhere"))


class ScanTest(Base):
    def test_a_renamed_photo_keeps_its_tags_and_text(self):
        c = self.photos("a.jpg", "b.jpg")
        a = self.id_of(c, "a.jpg")
        db.add_tags(c, [a], ["вила"])
        ocr.save_text(c, a, "Поправен текст", True)
        (self.pics / "a.jpg").rename(self.pics / "ново име.jpg")
        stats = db.scan_root(c, str(self.pics))
        self.assertEqual((stats["moved"], stats["added"], stats["missing"]), (1, 0, 0))
        hit = db.search(c, "вила")["items"]
        self.assertEqual([(i["id"], i["name"]) for i in hit], [(a, "ново име.jpg")])
        ocr.sync_files(c)
        self.assertEqual(ocr.text_of(c, a)["text"], "Поправен текст")
        self.assertEqual(ocr.text_of(c, a)["meta"]["edited"], "true")

    def test_two_equal_files_are_not_guessed(self):
        c = self.photos("a.jpg")
        (self.pics / "b.jpg").write_bytes((self.pics / "a.jpg").read_bytes())
        for n in ("a.jpg", "b.jpg"):
            os.utime(self.pics / n, (1000, 1000))
        db.scan_root(c, str(self.pics))
        for n in ("a", "b"):
            (self.pics / f"{n}.jpg").rename(self.pics / f"{n}2.jpg")
        self.assertEqual(db.scan_root(c, str(self.pics))["added"], 2)

    def test_skipped_files_are_counted(self):
        self.photos("a.jpg")
        for n in ("x.heic", "y.MOV", "z.pdf", "бележка.txt", ".скрит.heic"):
            (self.pics / n).write_bytes(b"x")
        (self.pics / "счупена.jpg").write_bytes(b"x")
        c = self.conn()
        want = {"формат, който още не се чете": 1, "видео": 1, "PDF": 1, "повреден файл": 1}
        self.assertEqual(db.scan_root(c, str(self.pics))["skipped"], want)
        self.assertEqual(db.scan_all(c)["skipped"], want)

    def test_date_from_the_name(self):
        for name, want in {
            "IMG_20230615_123456.jpg": "2023-06-15 12:34:56", "PXL_20230615_123456789.jpg": "2023-06-15 12:34:56",
            "Screenshot_2023-06-15-12-34-56.png": "2023-06-15 12:34:56", "WhatsApp Image 2023-06-15 at 12.34.56.jpeg": "2023-06-15 12:34:56",
            "IMG-20230615-WA0001.jpg": "2023-06-15 00:00:00", "2023-06-15.jpg": "2023-06-15 00:00:00",
            "IMG_20231345_1.jpg": None, "359888123456.jpg": None, "20991231.jpg": None, "DSC_1234.jpg": None, "2023-0615.jpg": None,
        }.items():
            self.assertEqual(db.date_from_name(name), want, name)
        c = self.photos("IMG_20200101_100000.jpg", "IMG_20210101_100000.jpg")
        for n in os.listdir(self.pics):
            os.utime(self.pics / n, (1000, 1000))  # as after a copy
        db.scan_root(c, str(self.pics))
        self.assertEqual([i["name"] for i in db.search(c)["items"]], ["IMG_20210101_100000.jpg", "IMG_20200101_100000.jpg"])


class Server(Base):
    def setUp(self):
        super().setUp()
        self.c = self.photos("a.jpg", "b.jpg", "c.jpg")
        self.session = Session(self.db)
        self.httpd = serve(self.db, self.base / "thumbs", "127.0.0.1", 0, self.session)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.ids = [r[0] for r in self.c.execute("SELECT id FROM images ORDER BY id")]

    def ask(self, path, body=None, raw=None, **headers):
        h = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(h.close)
        data = raw if raw is not None else None if body is None else json.dumps(body).encode()
        if data is not None:
            headers = {"Content-Type": "application/json", **headers}
        h.request("GET" if data is None else "POST", path, data, headers)
        r = h.getresponse()
        text = r.read()
        self.headers = r.headers
        return r.status, json.loads(text) if r.headers.get_content_type() == "application/json" else text

    def ok(self, *a, **kw):
        status, data = self.ask(*a, **kw)
        self.assertEqual(status, 200, data)
        return data


class LocalServerTest(Server):
    def test_other_sites_see_nothing(self):
        paths = ("/api/images", "/api/tags", "/api/export", "/api/backups", f"/thumb/{self.ids[0]}", f"/image/{self.ids[0]}", "/api/text/1")
        for headers in ({"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://evil.example"}):
            for path in paths:
                self.assertEqual(self.ask(path, **headers)[0], 403, (path, headers))
        self.assertEqual(self.ask("/", Host="evil.example")[0], 403)
        for path in paths:
            self.assertEqual(self.ask(path, **{"Sec-Fetch-Site": "same-origin"})[0], 200, path)
        self.assertEqual(self.ask("/", **{"Sec-Fetch-Site": "cross-site"})[0], 200)  # a link to the page itself shows nothing to the site

    def test_only_json_is_accepted(self):
        body = json.dumps({"ids": self.ids, "tags": ["чужд"]}).encode()
        for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            self.assertEqual(self.ask("/api/tags/add", raw=body, **{"Content-Type": kind})[0], 403)
        self.assertEqual(db.tag_counts(self.c), [])
        self.assertEqual(self.ask("/api/tags/add", raw=body, **{"Content-Type": "application/json; charset=utf-8"})[0], 200)

    def test_the_page_cannot_be_put_in_another_page(self):
        self.ok("/")
        self.assertIn("frame-ancestors 'none'", self.headers["Content-Security-Policy"])
        self.assertEqual(self.headers["X-Content-Type-Options"], "nosniff")

    def test_every_mistake_gets_an_answer_in_words(self):
        a = self.ids[0]
        cases = [("/api/images?offset=x", None, 400), ("/api/images?limit=-5", None, 400), ("/thumb/99999999999999999999", None, 404),
                 ("/image/x", None, 404), ("/api/tags/add", {"ids": [999], "tags": ["x"]}, 404), ("/api/tags/add", {"ids": ["q"], "tags": ["x"]}, 400),
                 ("/api/tags/add", {"ids": a, "tags": ["x"]}, 400), ("/api/tags/add", {"ids": [a], "tags": ['""']}, 400),
                 ("/api/tags/add", {"ids": [a], "tags": [5]}, 400), ("/api/tags/add", ["q"], 400), ("/api/tags/rename", {"old": "x", "new": ""}, 400),
                 ("/api/rotate", {"ids": [a], "degrees": "x"}, 400), ("/api/roots", {"path": ""}, 400), ("/api/roots", {"path": 5}, 400),
                 ("/api/rules", {"words": 5, "tag": "x"}, 400), ("/api/undo", {}, 400), ("/api/backups/restore", {"name": "../gallery.db"}, 400),
                 ("/api/settings", {"vocab_threshold": "abc"}, 400), ("/api/settings", {"max_auto_tags": "0"}, 400),
                 ("/api/settings", {"ocr_scope": "x"}, 400), ("/api/settings", {"texts_dir": "texts"}, 400), ("/api/settings", {"opus_enabled": "да"}, 400)]
        for path, body, want in cases:
            status, got = self.ask(path, body)
            self.assertEqual(status, want, (path, body, got))
            self.assertRegex(got["error"], "[а-я]{3}")
        self.assertEqual(self.ask("/api/tags/add", raw=b"{")[0], 400)
        logged = []
        self.session.log = logged.append
        with mock.patch.object(db, "all_tags", side_effect=RuntimeError("тайна")):
            status, got = self.ask("/api/tags/all")
        self.assertEqual((status, "тайна" in got["error"], "тайна" in logged[0]), (500, False, True))

    def test_settings_are_all_or_nothing(self):
        self.ask("/api/settings", {"max_auto_tags": "3", "vocab_threshold": "nan"})
        self.assertEqual(db.get_settings(self.c)["max_auto_tags"], "5")

    def test_photos_that_browsers_do_not_show(self):
        Image.new("RGB", (50, 40), "blue").save(self.pics / "скан.tif")
        Image.new("RGBA", (50, 40), (0, 0, 0, 0)).save(self.pics / "прозрачна.png")
        db.scan_root(self.c, str(self.pics))
        data = self.ok(f"/image/{self.id_of(self.c, 'скан.tif')}")
        self.assertEqual((self.headers["Content-Type"], Image.open(io.BytesIO(data)).size), ("image/jpeg", (50, 40)))
        data = self.ok(f"/thumb/{self.id_of(self.c, 'прозрачна.png')}")
        self.assertEqual(Image.open(io.BytesIO(data)).getpixel((5, 5)), (255, 255, 255))

    def test_opus_only_after_it_is_switched_on(self):
        ocr.save_text(self.c, self.ids[0], "текст", False)
        with mock.patch.object(verify, "available", return_value=(True, "")), mock.patch.object(verify, "start", return_value={}) as start:
            self.assertFalse(self.ok(f"/api/text/{self.ids[0]}")["can_verify"])
            self.assertEqual(self.ask(f"/api/verify/{self.ids[0]}", {})[0], 403)
            start.assert_not_called()
            self.ok("/api/settings", {"opus_enabled": "1"})
            self.assertTrue(self.ok(f"/api/text/{self.ids[0]}")["can_verify"])
            self.ok(f"/api/verify/{self.ids[0]}", {})
            start.assert_called_once()

    def test_the_text_before_opus_can_come_back(self):
        a = self.ids[0]
        ocr.save_text(self.c, a, "мой текст", True)
        md = ocr.text_file(ocr.texts_root(self.c), str(self.pics / "a.jpg"))

        def claude(*args, **kw):
            md.write_text(md.read_text("utf-8").replace("мой", "чужд"), "utf-8")
            return mock.Mock(returncode=0, stdout="1", stderr="")

        with mock.patch("subprocess.run", side_effect=claude):
            verify._run(str(self.pics / "a.jpg"), 0, md, self.base / "work", a, self.db)
        got = self.ok(f"/api/text/{a}")
        self.assertEqual((got["text"], got["previous"]), ("чужд текст", True))
        self.ok(f"/api/text-previous/{a}", {})
        self.assertEqual(self.ok(f"/api/text/{a}")["text"], "мой текст")
        self.assertEqual(db.search(self.c, "мой")["total"], 1)
        self.assertEqual(self.ask(f"/api/text-previous/{self.ids[1]}", {})[0], 400)

    def test_copies_from_the_page(self):
        self.ok("/api/tags/add", {"ids": self.ids, "tags": "вила"})
        name = self.ok("/api/backups", {})["copies"][0]["name"]
        self.ok("/api/tags/remove", {"ids": self.ids, "tags": ["вила"]})
        self.ok(f"/thumb/{self.ids[0]}")
        self.ok("/api/backups/restore", {"name": name})
        self.assertEqual(self.ok("/api/tags"), [{"name": "вила", "count": 3, "auto": 0}])
        self.assertFalse((self.base / "thumbs").exists())  # their numbers may now belong to other photos
        self.assertEqual([c["reason"] for c in self.ok("/api/backups")["copies"]], ["restore", "hand"])
        self.assertEqual(self.ask("/api/undo", {})[0], 400)  # nothing from before is taken back
        self.ok("/api/export")
        self.assertIn("attachment", self.headers["Content-Disposition"])


class UndoTest(Server):
    def state(self):
        """Everything about tags, whatever the numbers of the tags are."""
        get = lambda sql: sorted(map(tuple, self.c.execute(sql)), key=repr)
        return [get("SELECT it.image_id, t.name, it.source, it.score, it.note, it.was FROM image_tags it JOIN tags t ON t.id = it.tag_id"),
                get("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id"),
                get("SELECT * FROM vocab"), get("SELECT * FROM text_rules"), get("SELECT * FROM tag_alias")]

    def setUp(self):
        super().setUp()
        a, b, c = self.ids
        db.add_tags(self.c, [a, b], ["вила"])
        db.add_tags(self.c, [b], ["къща"])
        db.remove_tags(self.c, [c], ["къща"])
        with self.c:
            self.c.execute("INSERT INTO image_tags VALUES (?, ?, 'auto', 0.9, 'прилича', NULL)", (c, db._tag_id(self.c, "море")))
            self.c.execute("INSERT INTO image_tags VALUES (?, ?, 'manual', NULL, 'папка', 'folder')", (a, db._tag_id(self.c, "море")))
        ocr.set_rule(self.c, "вила", "вила")
        db.set_vocab(self.c, "вила", "a photo of a villa")

    def test_every_action_on_tags_can_be_taken_back(self):
        a, b, c = self.ids
        steps = [("add", {"ids": self.ids, "tags": "вила, къща, нов"}), ("remove", {"ids": self.ids, "tags": ["вила", "море"]}),
                 ("confirm", {"ids": self.ids}), ("confirm", {"ids": [c], "tags": ["море"]}), ("unconfirm", {"ids": [a], "tags": ["море"]}),
                 ("rename", {"old": "вила", "new": "къща"}), ("rename", {"old": "вила", "new": "дом"}), ("delete", {"tag": "вила"})]
        states = []
        for path, body in steps:
            before = self.state()
            step = self.ok(f"/api/tags/{path}", body)["undo"]
            self.assertNotEqual(self.state(), before, path)
            self.ok("/api/undo", {"id": step})
            self.assertEqual(self.state(), before, path)
        for path, body in steps:  # and one after another, back to the beginning
            states.append((self.state(), self.ok(f"/api/tags/{path}", body)["undo"]))
        self.assertEqual(self.ask("/api/undo", {"id": states[0][1]})[0], 400)  # something newer is above it
        for before, _ in reversed(states):
            self.ok("/api/undo", {})
            self.assertEqual(self.state(), before)

    def test_a_turn_is_taken_back_in_its_place(self):
        """Tag, turn, tag: every step back is the last one that is left."""
        a, b, _ = self.ids
        turned = lambda: db.rotations(self.c, [a, b])
        db.rotate(self.c, [b], 180)
        self.ok("/api/tags/add", {"ids": [a], "tags": "нов"})
        step = self.ok("/api/rotate", {"ids": [a, b], "degrees": 90})
        self.assertEqual(step["rotation"], {str(a): 90, str(b): 270})
        self.ok("/api/tags/add", {"ids": [a], "tags": "друг"})
        self.assertEqual(self.ask("/api/undo", {"id": step["undo"]})[0], 400)  # the tag is newer
        self.assertEqual(self.ok("/api/undo", {})["rotation"], {})
        with self.c:
            self.c.execute("INSERT INTO embeddings(image_id, model, mtime, vec) VALUES (?, 'm', 0, x'00')", (a,))
        back = self.ok("/api/undo", {})
        self.assertEqual((back["label"], back["rotation"], back["tags"]), ("завъртане", {str(a): 0, str(b): 180}, {}))
        self.assertEqual(turned(), {a: 0, b: 180})
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0], 0)  # it is looked at again
        self.assertIn("нов", db.tags_for(self.c, [a])[a]["tags"])
        self.ok("/api/undo", {})
        self.assertNotIn("нов", db.tags_for(self.c, [a])[a]["tags"])

    def test_a_photo_that_is_gone_is_told_from_a_broken_one(self):
        a, b, _ = self.ids
        self.ok("/api/rotate", {"ids": [a, b], "degrees": 90})
        (self.pics / "a.jpg").unlink()
        (self.pics / "b.jpg").write_bytes(b"x")
        self.assertEqual([self.ask(f"/{what}/{i}")[0] for i in (a, b) for what in ("image", "thumb")], [404, 404, 500, 500])

    def test_answers_for_one_tag_on_many_photos(self):
        """The review by tag: some photos are a yes and some a no, and it is one step back."""
        with self.c:
            self.c.executemany("INSERT INTO images(path, name, size, mtime) VALUES (?, 'x', 1, 1)", [(f"/x/{i}",) for i in range(50)])
            ids = [r[0] for r in self.c.execute("SELECT id FROM images WHERE path LIKE '/x/%' ORDER BY id")]
            for name in ("договор", "сметка"):
                self.c.executemany("INSERT INTO image_tags VALUES (?, ?, 'text', 0.8, 'x', NULL)", [(i, db._tag_id(self.c, name)) for i in ids])
        db.confirm_auto(self.c, ids[:1], ["договор"])
        found = lambda q="", **kw: db.search(self.c, q, **kw)["total"]
        self.session.folders = ["/x"]
        self.assertEqual(self.ok("/api/images?review=1&suggest=" + quote("договор"))["total"], 49)  # not the confirmed one
        before = self.state()
        step = self.ok("/api/tags/decide", {"tags": ["договор"], "yes": ids[1:48], "no": ids[48:]})["undo"]
        self.assertEqual((found(suggest="договор"), found(suggest="сметка"), found("таг:договор")), (0, 50, 48))
        db.remove_tags(self.c, ids[48:], ["договор"])  # already rejected
        self.ok("/api/undo", {"id": step})
        self.assertEqual(self.state(), before)
        for wrong in ({"tags": ["договор"]}, {"tags": [], "yes": ids}, {"tags": ["а", "б"], "yes": ids}, {"tags": ["договор"], "yes": 3}):
            self.assertEqual(self.ask("/api/tags/decide", wrong)[0], 400, wrong)
        self.assertEqual(self.state(), before)

    def test_similar_over_the_server(self):
        self.assertEqual(self.ok(f"/api/images?like={self.ids[0]}")["total"], 0)  # not seen by the model yet
        self.assertEqual(self.ask("/api/images?like=x")[0], 400)
        with self.c:
            self.c.executemany("INSERT INTO embeddings(image_id, model, mtime, vec) VALUES (?, 'm', 0, ?)",
                               [(i, ai.to_blob(np.array(v, np.float32))) for i, v in zip(self.ids, ([1, 0], [0, 1], [.8, .6]))])
        self.assertEqual([i["id"] for i in self.ok(f"/api/images?like={self.ids[0]}")["items"]], [self.ids[2], self.ids[1]])

    def test_undo_of_many(self):
        with self.c:
            self.c.executemany("INSERT INTO images(path, name, size, mtime) VALUES (?, 'x', 1, 1)", [(f"/x/{i}",) for i in range(12000)])
        ids = [r[0] for r in self.c.execute("SELECT id FROM images")]
        db.add_tags(self.c, ids, ["много"])
        before = self.state()
        self.ok("/api/tags/remove", {"ids": ids, "tags": ["много"]})
        self.ok("/api/undo", {})
        self.assertEqual(self.state(), before)


class TagsTest(Base):
    def test_quotes(self):
        c = self.photos("a.jpg")
        db.add_tags(c, [1], ['"стара къща"', "„Вихрен“", "хижа „Мальовица“"])
        self.assertEqual({t["name"] for t in db.tag_counts(c)}, {"стара къща", "вихрен", "хижа „мальовица“"})
        for tag in db.tag_counts(c):  # as the page searches for a tag that is clicked
            self.assertEqual(db.search(c, f'"{tag["name"]}"')["total"], 1, tag)

    def test_rules_words_and_folders_follow_a_new_name(self):
        c = self.photos("Вила/a.jpg", "Вила/b.jpg")
        a, b = (r[0] for r in c.execute("SELECT id FROM images ORDER BY path"))
        ocr.set_rule(c, "договор", "вила")
        db.set_vocab(c, "вила", "a photo of a villa")
        autotag.retag(c)
        db.confirm_auto(c, [a], ["вила"])
        db.rename_tag(c, "вила", "къща на село")
        with c:
            c.execute("INSERT INTO ocr(image_id, mtime, text, norm) VALUES (?, 1, 'договор', 'договор')", (b,))
        for _ in range(2):
            autotag.retag(c)
            self.assertEqual({t["name"]: t["count"] for t in db.tag_counts(c) if t["name"] != "pics"}, {"къща на село": 2})
        self.assertEqual([v["prompt"] for v in db.vocab(c) if v["tag"] == "къща на село"], ["a photo of a villa"])
        db.rename_tag(c, "къща на село", "вила")  # and back
        autotag.retag(c)
        self.assertEqual({t["name"]: t["count"] for t in db.tag_counts(c) if t["name"] != "pics"}, {"вила": 2})

    def test_a_deleted_tag_is_not_suggested_again(self):
        c = self.photos("Вила/a.jpg")
        ocr.set_rule(c, "договор", "вила")
        db.set_vocab(c, "вила", "a photo of a villa")
        autotag.retag(c)
        self.assertEqual(db.delete_tag(c, "вила"), 1)
        make_img(self.pics / "Вила" / "нова.jpg", "blue", (99, 99))
        db.scan_root(c, str(self.pics))
        autotag.retag(c)
        self.assertNotIn("вила", {t["name"] for t in db.tag_counts(c)})
        self.assertEqual([v["enabled"] for v in db.vocab(c) if v["tag"] == "вила"], [False])
        db.add_tags(c, [1], ["вила"])  # wanted again
        autotag.retag(c)
        self.assertEqual({t["name"]: t["count"] for t in db.tag_counts(c)}["вила"], 2)

    def test_merging_keeps_a_confirmation(self):
        c = self.photos("a.jpg")
        with c:
            c.execute("INSERT INTO image_tags VALUES (1, ?, 'auto', 0.8, 'x', NULL)", (db._tag_id(c, "вила"),))
        db.add_tags(c, [1], ["вилла"])
        db.rename_tag(c, "вилла", "вила")
        self.assertEqual([tuple(r) for r in c.execute("SELECT source, score, note, was FROM image_tags")], [("manual", None, None, None)])



class NothingGoesOutTest(Base):
    """The libraries of the models have habits of their own."""

    def run_alone(self, code: str) -> str:
        """In a new process and a home folder without anything, as on the first start."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HF_", "ORT_", "XDG_", "TRANSFORMERS_"))}
        env |= {"HOME": str(self.base), "PYTHONPATH": str(Path(program.__file__).parents[1])}
        done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    @unittest.skipUnless(ai.available()[0], "no transformers")
    def test_hugging_face_is_asked_only_during_a_download(self):
        out = self.run_alone("""
import socket
asked = []
def nobody(host, *args, **kw):
    asked.append(host)
    raise OSError("no internet")
socket.getaddrinfo = nobody
from gallery import ai
from huggingface_hub import hf_hub_download
from huggingface_hub.utils import build_hf_headers, _detect_agent
build_hf_headers()  # every loading of a model does this, also with local_files_only
print(len(asked))
_detect_agent._registry = None
with ai.online():
    with ai.online():
        pass
    build_hf_headers()
print(sorted(set(asked)))
del asked[:]
_detect_agent._registry = None
build_hf_headers()
print(len(asked))
""")
        self.assertEqual(out.splitlines(), ["0", "['huggingface.co']", "0"])

    @unittest.skipUnless(importlib.util.find_spec("onnxruntime"), "no onnxruntime")
    def test_onnxruntime_does_not_tell_microsoft(self):
        self.run_alone("import gallery, onnxruntime; onnxruntime.SessionOptions(); onnxruntime.get_available_providers()")
        self.assertEqual([p.name for p in self.base.rglob("*")], [])  # its number of the computer and its queue of news


if __name__ == "__main__":
    unittest.main()
