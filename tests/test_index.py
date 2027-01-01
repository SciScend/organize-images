"""What the search by meaning keeps in the database: the update from version 3, and the marks that say what changed."""

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from gallery import autotag, backup, db, ocr

VERSION_3 = Path(__file__).with_name("schema-3.sql")  # written by the code of that version


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "gallery.db"

    def old(self):
        c = sqlite3.connect(self.db)
        c.executescript(VERSION_3.read_text("utf-8"))
        self.addCleanup(c.close)
        return c

    def conn(self):
        c = db.connect(self.db)
        self.addCleanup(c.close)
        return c


class UpdateTest(Base):
    def test_every_old_row_is_the_same(self):
        old = self.old()
        tables = [n for n, in old.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'")]
        columns = {t: ", ".join(r[1] for r in old.execute(f"PRAGMA table_info({t})")) for t in tables}
        rows = lambda c: {t: [tuple(r) for r in c.execute(f"SELECT {columns[t]} FROM {t} ORDER BY {columns[t]}")] for t in tables}
        before = rows(old)
        self.assertGreater(sum(map(len, before.values())), 15)
        c = self.conn()
        self.assertEqual((db._version(c), rows(c)), (db.VERSION, before))
        # nothing is computed yet: all texts wait
        self.assertEqual([tuple(r) for r in c.execute("SELECT (SELECT COUNT(*) FROM text_index), (SELECT COUNT(*) FROM words), (SELECT COUNT(*) FROM changed)")], [(0, 0, 4)])
        self.assertEqual({tuple(r) for r in c.execute("SELECT reader, tried FROM ocr")}, {("", "")})
        self.assertEqual(len(list(self.db.parent.glob("gallery-*-update.db"))), 1)

    def test_the_marks_are_no_work_of_the_user(self):
        self.old()
        c = self.conn()
        before = backup.fingerprint(c)
        with c:
            c.execute("INSERT INTO phrase_vectors VALUES ('x', 'm', X'00')")
            c.execute("UPDATE changed SET mark = random()")
            c.execute("INSERT INTO settings VALUES ('look_scale', '1 2'), ('suggested_by', 'signals')")
        self.assertEqual(backup.fingerprint(c), before)


class MarkTest(Base):
    def setUp(self):
        super().setUp()
        self.old()
        self.c = self.conn()
        with self.c:
            self.index(1, 3)

    def index(self, *ids):
        for i in ids:
            self.c.execute("INSERT INTO words(rowid, body) VALUES (?, 'x')", (i,))
            self.c.execute("INSERT OR REPLACE INTO text_index VALUES (?, 'w', 'v')", (i,))
            self.c.execute("INSERT OR REPLACE INTO text_vectors VALUES (?, 0, 0, 1, X'00')", (i,))

    def changes(self, sql, *params):
        """Which marks are other ones after this."""
        marks = lambda: dict(self.c.execute("SELECT what, mark FROM changed").fetchall())
        before = marks()
        with self.c:
            self.c.execute(sql, params)
        return {what for what, mark in marks().items() if mark != before[what]}

    def ready(self):
        """Images whose text is prepared, whose words are in the index, that have vectors."""
        return tuple([r[0] for r in self.c.execute(sql)] for sql in (
            "SELECT image_id FROM text_index WHERE words != '' ORDER BY 1", "SELECT rowid FROM words ORDER BY 1", "SELECT image_id FROM text_vectors ORDER BY 1"))

    def test_what_older_code_writes_is_noticed(self):
        """An older version of the program can work with this database. It writes in its own way and knows nothing of the index."""
        self.assertEqual(self.changes("INSERT OR REPLACE INTO ocr(image_id, mtime, text, norm) VALUES (3, 1, 'друг текст', 'друг текст')"), {"texts"})
        self.assertEqual(self.ready()[0], [1])  # the text of 3 waits to be prepared again
        self.assertEqual(self.changes("INSERT INTO tags(name) VALUES ('нов')"), set())  # a tag that is on no image finds nothing
        self.assertEqual(self.changes("INSERT INTO image_tags(image_id, tag_id) VALUES (1, (SELECT id FROM tags WHERE name = 'нов'))"), {"tags"})
        self.assertEqual(self.changes("UPDATE tags SET name = 'стар' WHERE name = 'нов'"), {"tags"})
        self.assertEqual(self.changes("DELETE FROM image_tags WHERE image_id = 1"), {"tags"})
        self.assertEqual(self.changes("INSERT INTO images(path, name, size, mtime) VALUES ('/sample/pics/n.jpg', 'n.jpg', 1, 1)"), {"images"})
        self.assertEqual(self.changes("UPDATE images SET kind = 'other' WHERE id = 1"), {"images"})
        self.assertEqual(self.changes("UPDATE images SET kind = 'other', rotation = 90 WHERE id = 1"), set())  # the same kind
        self.assertEqual(self.changes("INSERT OR REPLACE INTO embeddings VALUES (2, 'fake', 6, X'003C003C')"), {"looks"})
        self.assertEqual(self.changes("DELETE FROM embeddings"), {"looks"})

    def test_a_text_that_is_the_same_keeps_its_index(self):
        self.assertEqual(self.changes("UPDATE ocr SET text = text, tags = 'a', review = 1"), set())
        self.assertEqual(self.ready()[0], [1, 3])
        self.assertEqual(self.changes("UPDATE ocr SET text = 'поправен' WHERE image_id = 1"), {"texts"})
        self.assertEqual(self.ready()[0], [3])

    def test_a_missing_image_leaves_the_words_and_a_deleted_one_leaves_everything(self):
        self.changes("UPDATE images SET missing = 1 WHERE id = 1")
        self.assertEqual(self.ready(), ([3], [3], [1, 3]))
        self.changes("DELETE FROM images WHERE id = 1")
        self.assertEqual(self.ready(), ([3], [3], [3]))
        self.changes("DELETE FROM ocr WHERE image_id = 3")
        self.assertEqual(self.ready(), ([], [], []))

    def test_only_a_new_text_from_a_file_waits(self):
        """Whoever changes only the tags or the date of a .md file does not make all its vectors again."""
        texts = self.db.parent / "texts"
        file = ocr.text_file(texts, "/sample/pics/dogovor.jpg")
        file.parent.mkdir(parents=True)
        load = lambda: ocr._load_file(self.c, db.get_image(self.c, 1), file)
        file.write_text("---\ntags: друго\n---\n\nДоговор за наем на лодка\n", "utf-8")
        os.utime(file, (100, 100))
        self.assertTrue(load())
        self.assertEqual(self.ready()[0], [1, 3])
        self.assertEqual(tuple(self.c.execute("SELECT tags, file_mtime, reader FROM ocr WHERE image_id = 1").fetchone()), ("друго", 100.0, "file"))
        file.write_text("Договор за наем на две лодки\n", "utf-8")
        self.assertTrue(load())
        self.assertEqual(self.ready()[0], [3])

    def test_a_text_from_a_file_is_never_read_over(self):
        row = lambda: tuple(self.c.execute("SELECT text, norm, file_mtime, tags, tags_by, reader, tried FROM ocr WHERE image_id = 1").fetchone())
        before = row()
        self.assertIsNotNone(before[2])
        ocr._save(self.c, [({"id": 1, "mtime": 5.5, "rotation": 0}, "Прочетено")])
        self.assertEqual(row(), before)
        with self.c:
            self.c.execute("DELETE FROM ocr WHERE image_id = 1")  # as sync_files does when the file is gone
        ocr._save(self.c, [({"id": 1, "mtime": 5.5, "rotation": 0}, "Прочетено")])
        self.assertEqual(row(), ("Прочетено", "прочетено", None, "", None, "tesseract", "tesseract"))


class AmongTest(Base):
    def test_a_long_list_in_its_own_order(self):
        c = self.conn()
        with c:
            c.executemany("INSERT INTO images(id, path, name, size, mtime) VALUES (?, ?, 'n', 1, 1)", ((i, f"/p/{i:05}.jpg") for i in range(1, 6001)))
        wanted = [i * 7 % 6007 for i in range(1, 5001)]
        there = [i for i in wanted if 1 <= i <= 6000]
        began = time.perf_counter()
        found = db.search(c, among=wanted, offset=2000, limit=300)
        self.assertLess(time.perf_counter() - began, 0.5)  # 7 s when the list was gone through for every photo; 30 ms now
        self.assertEqual((found["total"], [i["id"] for i in found["items"]]), (len(there), there[2000:2300]))
        self.assertEqual(db.search(c, among=[])["total"], 0)


class ThreadsTest(unittest.TestCase):
    def test_numpy_has_one_thread(self):
        self.assertTrue(os.environ["OPENBLAS_NUM_THREADS"])
        self.assertIsNotNone(autotag.np)


if __name__ == "__main__":
    unittest.main()
