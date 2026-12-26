"""Tags that a model chose after reading a document, kept in the .md file of its text."""

import unittest

from gallery import autotag, db, kinds, ocr, verify
from test_kinds import KindBase
from test_safety import Server


def write_md(c, path, front, text):
    f = ocr.text_file(ocr.texts_root(c), str(path))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"---\n{front}\n---\n\n{text}\n", "utf-8")
    return f


class LooksTest(KindBase):
    """An invented summons that looks just like three deeds tagged by hand."""

    SUMMONS = "ПРИЗОВКА по гражданско дело. Явете се в съда като свидетел."

    def setUp(self):
        super().setUp()
        self.c = self.library(deed1=("white", None), deed2=("white", None), deed3=("white", None), summons=("white", None))
        db.set_settings(self.c, {"by_kind_enabled": "0"})  # the looks count for documents too
        db.set_vocab(self.c, "лист", "a photo of a page")
        db.add_tags(self.c, [self.at[f"deed{i}"] for i in (1, 2, 3)], ["нотариален акт"])
        self.path = self.pics / "summons.png"

    def info(self):
        return db.tags_for(self.c, [self.at["summons"]])[self.at["summons"]]["info"]

    def run_all(self, model=True):
        ocr.sync_files(self.c)
        kinds.classify(self.c, self.model)
        autotag.retag(self.c, self.model if model else None)

    def test_the_summons_is_not_a_deed(self):
        write_md(self.c, self.path, "extracted_by: Opus-5.6\ntags: призовка, дело\ntags_by: Opus-5.6", self.SUMMONS)
        self.run_all()
        got = self.info()
        self.assertEqual(set(got), {"призовка", "дело"})
        self.assertEqual(got["дело"]["source"], "file")
        self.assertIn("Opus-5.6", got["дело"]["note"])
        self.run_all()  # and they are there after every run
        self.assertEqual(set(self.info()), {"призовка", "дело"})

    def test_what_it_had_by_its_looks_goes_away_without_the_model_too(self):
        self.run_all()
        self.assertIn("нотариален акт", self.info())
        write_md(self.c, self.path, "tags: дело\ntags_by: Opus-5.6", self.SUMMONS)
        self.run_all(model=False)
        self.assertEqual(set(self.info()), {"дело"})

    def test_read_but_nothing_fits(self):
        write_md(self.c, self.path, "tags:\ntags_by: Opus-5.6", self.SUMMONS)
        self.run_all()
        self.assertEqual(self.info(), {})

    def test_a_text_without_tags_changes_nothing(self):
        write_md(self.c, self.path, "extracted_by: Sonnet-5", self.SUMMONS)
        self.run_all()
        self.assertIn("нотариален акт", self.info())

    def test_rules_and_tags_of_the_user_stay(self):
        ocr.set_rule(self.c, "свидетел", "съд")
        db.add_tags(self.c, [self.at["summons"]], ["мое"])
        write_md(self.c, self.path, "tags: дело, мое\ntags_by: Opus-5.6", self.SUMMONS)
        self.run_all()
        self.assertEqual({t: i["source"] for t, i in self.info().items()}, {"дело": "file", "съд": "text"})
        self.assertIn("мое", db.tags_for(self.c, [self.at["summons"]])[self.at["summons"]]["tags"])


class FileTagsTest(Server):
    def setUp(self):
        super().setUp()
        db.set_settings(self.c, {"folder_enabled": "0"})
        self.files = [write_md(self.c, self.pics / f"{n}.jpg", "source: x\ntags: дело, съдебен документ\ntags_by: Opus-5.6", f"текст {n}")
                      for n in "ab"]
        self.scan()

    def scan(self):
        """A new scan with every file changed, and all automatic tags computed again."""
        for f in self.files:
            f.write_text(f.read_text("utf-8") + "\nред", "utf-8")
        self.ok("/api/scan", {})
        autotag.retag(self.c)

    def names(self):
        return {t["name"]: (t["count"], t["auto"]) for t in self.ok("/api/tags/all")}

    def test_confirm_take_back_and_remove(self):
        a, b, _ = self.ids
        self.ok("/api/tags/confirm", {"ids": [a], "tags": ["дело"]})
        self.ok("/api/tags/remove", {"ids": [b], "tags": ["дело"]})
        self.scan()
        self.assertEqual(self.names(), {"дело": (1, 0), "съдебен документ": (2, 2)})
        self.ok("/api/tags/unconfirm", {"ids": [a], "tags": ["дело"]})
        self.assertEqual(db.tags_for(self.c, [a])[a]["info"]["дело"]["source"], "file")

    def test_a_new_name_holds_for_the_files(self):
        step = self.ok("/api/tags/rename", {"old": "дело", "new": "съдебно дело"})["undo"]
        self.scan()
        self.assertEqual(self.names(), {"съдебно дело": (2, 2), "съдебен документ": (2, 2)})
        self.ok("/api/undo", {"id": step})
        self.scan()
        self.assertEqual(self.names(), {"дело": (2, 2), "съдебен документ": (2, 2)})

    def test_two_tags_merged(self):
        self.ok("/api/tags/rename", {"old": "съдебен документ", "new": "дело"})
        self.scan()
        self.assertEqual(self.names(), {"дело": (2, 2)})

    def test_a_deleted_tag_does_not_come_back(self):
        self.ok("/api/tags/delete", {"tag": "дело"})
        self.scan()
        self.assertEqual(self.names(), {"съдебен документ": (2, 2)})

    def test_saving_the_text_keeps_the_tags(self):
        self.ok(f"/api/text/{self.ids[0]}", {"text": "поправен", "reviewed": True})
        meta, body = ocr.parse_md(self.files[0].read_text("utf-8"))
        self.assertEqual((meta["tags"], meta["tags_by"], meta["edited"], body), ("дело, съдебен документ", "Opus-5.6", "true", "поправен"))
        autotag.retag(self.c)
        self.assertEqual(self.names()["дело"], (2, 2))

    def test_the_text_before_opus_comes_back_with_the_present_tags(self):
        old = verify.previous_file(self.db, str(self.pics / "a.jpg"))
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("---\nsource: x\n---\n\nпредишен\n", "utf-8")
        self.ok(f"/api/text-previous/{self.ids[0]}", {})
        meta, body = ocr.parse_md(self.files[0].read_text("utf-8"))
        self.assertEqual((meta["source"], meta["tags"], meta["tags_by"], body), ("x", "дело, съдебен документ", "Opus-5.6", "предишен"))

    def test_files_read_by_an_older_version_are_asked_for_tags(self):
        with self.c:
            self.c.execute("UPDATE ocr SET tags = '', tags_by = NULL")  # as the update of the database leaves them
        self.assertEqual(ocr.sync_files(self.c), 2)
        self.assertEqual(ocr.sync_files(self.c), 0)
        autotag.retag(self.c)
        self.assertEqual(self.names()["дело"], (2, 2))


if __name__ == "__main__":
    unittest.main()
