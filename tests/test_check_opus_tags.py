"""The script that compares the tagged texts with their backup."""

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

from gallery import db

_spec = importlib.util.spec_from_file_location("check_opus_tags", Path(__file__).resolve().parent.parent / "scripts" / "check_opus_tags.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


class CheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.texts, self.backup = Path(tmp.name, "texts"), Path(tmp.name, "backup")
        self.texts.mkdir()
        self.put("mine", "edited: true", "моят  текст \n\n")
        self.put("read", "extracted_by: Sonnet-5", "прочетен\n")
        shutil.copytree(self.texts, self.backup)
        self.put("mine", "edited: true\ntags: дело\ntags_by: Opus-5.6", "моят  текст \n\n")
        self.put("read", "extracted_by: Sonnet-5\ntags:\ntags_by: Opus-5.6", "прочетен\n")
        self.progress = {"documents": {f"{n}.md": {"group": "ready", "state": "done"} for n in ("mine", "read")}}

    def put(self, name, front, body):
        (self.texts / f"{name}.md").write_text(f"---\n{front}\n---\n\n{body}", "utf-8")

    def bad(self):
        return script.check(self.texts, self.backup, self.progress)[0]

    def test_all_is_well(self):
        self.assertEqual(self.bad(), [])
        self.progress["documents"]["x.md"] = {"group": "photo", "state": "skipped", "reason": "не се отваря"}
        self.assertEqual(self.bad(), [])

    def test_each_problem_is_found(self):
        for name, front, body in (("mine", "edited: true\ntags_by: x", "моят текст\n"), ("mine", "tags_by: x", "моят  текст \n\n"),
                                  ("read", "extracted_by: Sonnet-5\ntags: а, б, в, г, д\ntags_by: x", "прочетен\n"),
                                  ("read", "extracted_by: Sonnet-5", "прочетен\n")):
            before = (self.texts / f"{name}.md").read_text("utf-8")
            self.put(name, front, body)
            self.assertEqual(len(self.bad()), 1, front)
            (self.texts / f"{name}.md").write_text(before, "utf-8")
        for state in ({"state": "todo"}, {"state": "skipped"}):
            self.progress["documents"]["read.md"] = {"group": "ready", **state}
            self.assertEqual(len(self.bad()), 1, state)
        del self.progress["documents"]["read.md"]
        self.assertEqual(len(self.bad()), 1)

    def test_the_database(self):
        def make(name, manual="дело", rejected="цена", document="/a/mine.jpg"):
            conn = db.connect(self.texts.parent / name)
            with conn:
                for n, path in enumerate((document, "/a/photo.jpg"), 1):
                    conn.execute("INSERT INTO images(id, path, name, size, mtime, kind) VALUES (?, ?, 'x.jpg', 1, 1, ?)", (n, path, "photo" if n == 2 else "document"))
                for n, (table, tag) in enumerate((("image_tags(image_id, tag_id, source)", manual), ("rejected(image_id, tag_id)", rejected)), 1):
                    conn.execute("INSERT INTO tags(id, name) VALUES (?, ?)", (n, tag))
                    conn.execute(f"INSERT INTO {table} VALUES (1, ?{', ?' if n == 1 else ''})", (n, "manual")[:3 - n])
            conn.close()
            return self.texts.parent / name

        self.progress["documents"]["a/mine.md"] = {"group": "ready", "state": "done"}
        old = make("old.db")
        self.assertEqual(script.check_database(make("same.db"), old, self.progress), [])
        for i, change in enumerate(({"manual": "друго"}, {"rejected": "друго"}, {"document": "/a/new.jpg"})):
            problems = script.check_database(make(f"{i}.db", **change), old, self.progress)
            self.assertEqual(len(problems), 3 if "document" in change else 1, problems)  # another path: its tags differ too


if __name__ == "__main__":
    unittest.main()
