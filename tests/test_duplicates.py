"""Files with the same content: finding them, the mark, the filter, and that they stay apart."""

import os
import shutil
import sqlite3
import threading
import unittest
from pathlib import Path
from unittest import mock

from gallery import db, duplicates, kinds
from test_start import Folders, ServerCase, ask, make_img, wait_for


def same_size(path: Path, like: Path):
    """A photo with other content and the same number of bytes."""
    make_img(path, "yellow", (60, 50))
    size = like.stat().st_size
    with open(path, "ab") as f:
        f.write(b"\0" * (size - path.stat().st_size))
    assert path.stat().st_size == size


class FindTest(Folders):
    """The first phone has a1 and a2, the second one b1 and a copy of a1 with another name and date."""

    def setUp(self):
        super().setUp()
        with open(self.a / "a1.jpg", "ab") as f:
            f.write(b"\0" * 4000)  # a size of its own
        self.copy = self.b / "Получени" / "друго име.jpg"
        self.copy.parent.mkdir()
        shutil.copyfile(self.a / "a1.jpg", self.copy)
        os.utime(self.copy, (1e9, 1e9))
        self.c = self.know(self.a, self.b)
        self.read = []

    def find(self, folder="", stop=None):
        real, self.read = duplicates.fingerprint, []
        with mock.patch.object(duplicates, "fingerprint", lambda row, stop: self.read.append(Path(row["path"]).name) or real(row, stop)):
            duplicates.find(self.c, folder, stop or threading.Event())
        return self.copies(folder)

    def copies(self, folder=""):
        return {i["name"]: i["copies"] for i in db.search(self.c, folder=folder)["items"] if i["copies"]}

    def id_of(self, name):
        return self.c.execute("SELECT id FROM images WHERE name = ?", (name,)).fetchone()[0]

    def scan(self):
        for f in (self.a, self.b):
            db.scan_root(self.c, str(f))

    def test_another_name_date_and_folder(self):
        self.assertEqual(self.copies(), {})
        self.assertEqual(self.find(), {"a1.jpg": 2, "друго име.jpg": 2})
        others = db.copies_of(self.c, self.id_of("a1.jpg"))
        self.assertEqual([(i["path"], i["copies"]) for i in others], [(str(self.copy), 2)])
        self.assertEqual(db.copies_of(self.c, self.id_of("a2.jpg")), [])
        self.assertEqual(db.view_counts(self.c)["duplicates"], 2)

    def test_copies_inside_one_folder(self):
        shutil.copy2(self.a / "a1.jpg", self.a / "Двор" / "a1 (1).jpg")
        self.scan()
        self.assertEqual(self.find([str(self.a)]), {"a1.jpg": 2, "a1 (1).jpg": 2})
        self.assertEqual(self.find([str(self.a), str(self.b)]), {"a1.jpg": 3, "a1 (1).jpg": 3, "друго име.jpg": 3})

    def test_only_the_open_folders_are_looked_at(self):
        self.assertEqual(self.find([str(self.a)]), {})
        self.assertEqual(self.read, [])
        self.assertEqual(self.find([str(self.a), str(self.b)]), {"a1.jpg": 2, "друго име.jpg": 2})
        self.assertEqual((self.copies([str(self.a)]), db.copies_of(self.c, self.id_of("a1.jpg"), [str(self.a)])), ({}, []))
        self.assertEqual(db.view_counts(self.c, [str(self.a)])["duplicates"], 0)
        # one file is no copy of itself, also when its folder is open twice
        self.assertEqual(self.find([str(self.a), str(self.a / "Двор")]), {})

    def test_the_same_size_is_not_enough(self):
        same_size(self.b / "чужда.jpg", self.a / "a1.jpg")
        self.scan()
        self.assertEqual(self.find(), {"a1.jpg": 2, "друго име.jpg": 2})
        self.assertEqual(sorted(self.read), ["a1.jpg", "друго име.jpg", "чужда.jpg"])  # the others have a size of their own

    def test_an_unchanged_file_is_read_once(self):
        self.find()
        self.assertEqual(len(self.read), 2)
        self.scan()
        self.assertEqual((self.find(), self.read), ({"a1.jpg": 2, "друго име.jpg": 2}, []))

    def test_a_changed_file_loses_the_mark(self):
        self.find()
        same_size(self.copy, self.a / "a1.jpg")
        self.scan()
        self.assertEqual((self.copies(), db.view_counts(self.c)["duplicates"]), ({}, 0))  # at once, before it is read again
        self.assertEqual((self.find(), self.read), ({}, ["друго име.jpg"]))
        shutil.copyfile(self.a / "a1.jpg", self.copy)
        self.scan()
        self.assertEqual(self.find(), {"a1.jpg": 2, "друго име.jpg": 2})
        self.copy.unlink()
        self.scan()
        self.assertEqual(self.copies(), {})

    def test_files_that_cannot_be_read_do_not_stop_the_others(self):
        for name in ("изчезнала.jpg", "променена.jpg", "забранена.jpg"):
            shutil.copyfile(self.a / "a1.jpg", self.a / name)
        self.scan()
        (self.a / "изчезнала.jpg").unlink()
        same_size(self.a / "променена.jpg", self.a / "a1.jpg")  # after the scan, which knows the old date
        os.utime(self.a / "променена.jpg", (1e9, 1e9))
        (self.a / "забранена.jpg").chmod(0)
        want = {"a1.jpg", "друго име.jpg"} | ({"забранена.jpg"} if os.geteuid() == 0 else set())
        self.assertEqual(set(self.find()), want)
        self.assertEqual(len(self.read), 5)

    def test_a_tag_on_one_copy_stays_there(self):
        self.find()
        one, two = self.id_of("a1.jpg"), self.id_of("друго име.jpg")
        db.add_tags(self.c, [one], ["вила"])
        db.add_tags(self.c, [two], ["море"])
        kinds.set_kind(self.c, [one], "document")
        self.find()
        tags = db.tags_for(self.c, [one, two])
        self.assertEqual((tags[one]["tags"], tags[two]["tags"]), (["вила"], ["море"]))
        self.assertEqual([(i["tags"], i["kind"]) for i in db.copies_of(self.c, one)], [(["море"], "photo")])

    def test_the_filter_puts_copies_together(self):
        shutil.copyfile(self.b / "b1.jpg", self.a / "Двор" / "ц.jpg")
        os.utime(self.a / "Двор" / "ц.jpg", (1.1e9, 1.1e9))
        self.scan()
        self.find()
        names = lambda **kw: [i["name"] for i in db.search(self.c, duplicates=True, **kw)["items"]]
        for sort, first in (("newest", None), ("oldest", {"a1.jpg", "друго име.jpg"}), ("name", {"a1.jpg", "друго име.jpg"}), ("path", {"a1.jpg", "друго име.jpg"})):
            got = names(sort=sort)
            pairs = [set(got[:2]), set(got[2:])]
            self.assertIn({"b1.jpg", "ц.jpg"}, pairs, sort)
            self.assertIn({"a1.jpg", "друго име.jpg"}, pairs, sort)
            if first:
                self.assertEqual(pairs[0], first, sort)
            pages = [db.search(self.c, duplicates=True, sort=sort, offset=k, limit=1) for k in range(4)]
            self.assertEqual(([p["items"][0]["name"] for p in pages], pages[0]["total"]), (got, 4))
        self.assertEqual(names(q="папка:двор"), ["ц.jpg"])
        kinds.set_kind(self.c, [self.id_of("b1.jpg")], "document")
        self.assertEqual((names(kind="document"), db.view_counts(self.c, kind="document")["duplicates"]), (["b1.jpg"], 1))

    def test_it_can_be_stopped(self):
        stop = threading.Event()
        real = duplicates.fingerprint

        def first(row, stop):
            stop.set()
            return real(row, stop)

        with mock.patch.object(duplicates, "fingerprint", first):
            duplicates.find(self.c, "", stop)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM content").fetchone()[0], 0)
        self.assertEqual(len(self.find()), 2)  # goes on the next time


class ServerTest(ServerCase):
    """In the running program, without the automatic tagging."""

    def setUp(self):
        super().setUp()
        shutil.copyfile(self.a / "a1.jpg", self.b / "копие.jpg")

    def open(self, *folders):
        ask(self.url + "/api/open", {"paths": [str(f) for f in folders]})
        wait_for(lambda: ask(self.url + "/api/open")["state"] == "ready")

    def found(self):
        return {i["name"] for i in ask(self.url + "/api/images?duplicates=1")["items"]}

    def test_the_whole_way(self):
        self.open(self.a, self.b)
        news = wait_for(lambda: (s := ask(self.url + "/api/auto")["duplicates"])["news"] and not s["working"] and s)["news"]
        got = ask(self.url + "/api/images")
        self.assertEqual((got["news"], {i["name"]: i["copies"] for i in got["items"]}), (news, {"a1.jpg": 2, "копие.jpg": 2, "a2.jpg": 0, "b1.jpg": 0}))
        self.assertEqual((self.found(), ask(self.url + "/api/counts")["duplicates"]), ({"a1.jpg", "копие.jpg"}, 2))
        one = next(i["id"] for i in got["items"] if i["name"] == "a1.jpg")
        self.assertEqual([i["path"] for i in ask(f"{self.url}/api/copies?id={one}")], [str(self.b / "копие.jpg")])
        # a photo that comes later is found after a new scan
        shutil.copyfile(self.b / "b1.jpg", self.a / "нова.jpg")
        ask(self.url + "/api/scan", {})
        wait_for(lambda: len(self.found()) == 4)
        ask(self.url + "/api/roots/remove", {"path": str(self.b)})
        self.assertEqual(self.found(), set())

    def test_opening_does_not_wait_and_other_folders_stop_it(self):
        seen, stopped = [], []

        def slow(row, stop):
            seen.append(row["path"])
            stopped.append(stop.wait(10))

        with mock.patch.object(duplicates, "fingerprint", slow):
            self.open(self.a, self.b)
            wait_for(lambda: seen)
            self.assertTrue(ask(self.url + "/api/auto")["duplicates"]["working"])
            self.assertEqual(self.names(), {"a1.jpg", "a2.jpg", "b1.jpg", "копие.jpg"})
            self.assertFalse(self.session.busy)  # no reason to stay when the window is closed
            self.open(self.b)
            self.assertEqual((stopped, len(seen)), ([True], 1))
        self.open(self.a, self.b)
        wait_for(lambda: len(self.found()) == 2)

    def test_a_mistake_is_logged_and_the_program_goes_on(self):
        log = []
        self.session.finder.log = log.append
        with mock.patch.object(duplicates, "find", side_effect=RuntimeError("беля")):
            self.open(self.a, self.b)
            wait_for(lambda: log)
        self.assertIn("беля", log[0])
        self.assertEqual(ask(self.url + "/api/counts")["all"], 4)


class OldDatabaseTest(Folders):
    def test_a_database_from_the_version_before(self):
        c = self.know(self.a, self.b)
        db.add_tags(c, [1], ["вила"])
        db.set_last_folders(c, [])
        with c:  # what the schema was in version 2
            c.execute("DROP TABLE content")
            c.execute("DELETE FROM settings WHERE key = 'last_folders'")
            c.execute("INSERT INTO settings VALUES ('last_folder', ?)", (str(self.b),))
            c.execute("PRAGMA user_version = 2")
        c.close()
        shutil.copyfile(self.a / "a1.jpg", self.b / "копие.jpg")
        c = self.conn()
        self.assertEqual((db._version(c), db.last_folders(c), db.tags_for(c, [1])[1]["tags"]), (db.VERSION, [str(self.b)], ["вила"]))
        copy = next(self.data.glob("gallery-*-update.db"))
        old = sqlite3.connect(copy)
        self.addCleanup(old.close)
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 2)
        db.scan_root(c, str(self.b))
        duplicates.find(c, "", threading.Event())
        self.assertEqual(db.view_counts(c)["duplicates"], 2)


if __name__ == "__main__":
    unittest.main()
