"""The screen that puts the tags in order: what it shows, merging, deleting, undo, the photos of one tag."""

import unittest
from urllib.parse import quote

from gallery import autotag, db, kinds, ocr
from test_file_tags import write_md
from test_kinds import LightModel
from test_safety import Server, make_img

SOURCES = {"папка": "folder", "дума": "auto", "подобни": "auto", "правило": "text", "научен": "text", "призовка": "file"}


class Manager(Server):
    def state(self):
        """Everything about tags, whatever the numbers of the tags are, and every .md file byte for byte."""
        get = lambda sql: sorted(map(tuple, self.c.execute(sql)), key=repr)
        return [get("SELECT it.image_id, t.name, it.source, it.score, it.note, it.was FROM image_tags it JOIN tags t ON t.id = it.tag_id"),
                get("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id"),
                get("SELECT * FROM vocab"), get("SELECT * FROM text_rules"), get("SELECT * FROM tag_alias"), self.files()]

    def files(self):
        return {str(f): f.read_bytes() for f in ocr.texts_root(self.c).rglob("*.md")}

    def tags(self):
        return {t["name"]: t for t in self.ok("/api/tags/all")}


class SourcesTest(Manager):
    """One library in which every source of tags gives a tag of its own."""

    def setUp(self):
        super().setUp()
        for i in range(5):
            make_img(self.pics / f"look{i}.png", (20, 20, 20), (50 + i, 50))
            make_img(self.pics / f"text{i}.png", (240, 240, 240), (70 + i, 50))
        make_img(self.pics / "Папка" / "f.png", (240, 240, 240), (90, 50))
        make_img(self.pics / "opus.png", (240, 240, 240), (91, 50))
        with self.c:
            self.c.execute("DELETE FROM vocab")
        db.set_vocab(self.c, "дума", "a photo of a thing")
        db.set_settings(self.c, {"by_kind_enabled": "0", "max_auto_tags": "8"})
        ocr.set_rule(self.c, "електромер", "правило")
        self.model = LightModel()
        self.scan()
        words = ["поляна сметана извор", "поляна сметана камък", "поляна сметана дърво", "поляна сметана извор камък", "електромер нощна тарифа"]
        for i, text in enumerate(words):
            write_md(self.c, self.pics / f"text{i}.png", "source: x", text)
        self.md = write_md(self.c, self.pics / "opus.png", "source: x\ntags: призовка\ntags_by: Opus-5.6", "явете се в съда")
        self.learned = ["научен", "подобни"]
        db.add_tags(self.c, [self.id_of(self.c, f"look{i}.png") for i in range(3)], ["подобни"])
        db.add_tags(self.c, [self.id_of(self.c, f"text{i}.png") for i in range(3)], ["научен"])
        self.scan()

    def scan(self):
        self.ok("/api/scan", {})
        autotag.embed_pending(self.c, self.model)
        kinds.classify(self.c, self.model)
        autotag.retag(self.c, self.model)

    def scan_again(self):
        """New photos of every sort come, the text files change, and everything is computed twice."""
        make_img(self.pics / "Папка" / "нова.png", (20, 20, 20), (99, 50))
        make_img(self.pics / "нов текст.png", (240, 240, 240), (98, 50))
        write_md(self.c, self.pics / "нов текст.png", "tags: призовка\ntags_by: Opus-5.6", "електромер")
        self.md.write_text(self.md.read_text("utf-8") + "\nред\n", "utf-8")
        self.scan()
        self.scan()

    def sources(self):
        return {(r[0], r[1]) for r in self.c.execute("SELECT DISTINCT t.name, it.source FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source != 'manual'")}

    def test_every_source_works_here(self):
        self.assertLessEqual(set(SOURCES.items()), self.sources())

    def test_a_deleted_tag_never_comes_back(self):
        self.ok("/api/tags/delete", {"tags": list(SOURCES)})
        self.scan_again()
        self.assertEqual(set(self.tags()) & set(SOURCES), set())

    def test_a_merged_tag_never_comes_back(self):
        self.ok("/api/tags/merge", {"tags": list(SOURCES), "into": "общ"})
        self.assertEqual(set(self.tags()) & {*SOURCES, "общ"}, {"общ"})
        self.scan_again()
        self.assertEqual(set(self.tags()) & {*SOURCES, "общ"}, {"общ"})
        new = [self.id_of(self.c, n) for n in ("нова.png", "нов текст.png")]
        for i, t in db.tags_for(self.c, new).items():  # and the new photos get the new name
            self.assertIn("общ", t["auto"], i)

    def test_a_renamed_tag_never_comes_back(self):
        for name in SOURCES:
            self.ok("/api/tags/rename", {"old": name, "new": f"{name} две"})
        self.scan_again()
        self.assertEqual(set(self.tags()) & set(SOURCES), set())
        self.assertLessEqual({f"{n} две" for n in SOURCES}, set(self.tags()))

    def test_undo_brings_back_exactly_what_was(self):
        a, b = self.id_of(self.c, "opus.png"), self.id_of(self.c, "f.png")
        db.remove_tags(self.c, [a], ["дума"])
        db.remove_tags(self.c, [b], ["научен", "папка"])
        db.confirm_auto(self.c, [a], ["призовка"])
        autotag.retag(self.c, self.model)  # the learned tags follow what was removed
        before = self.state()
        self.assertTrue(before[1] and before[5])
        for path, body in (("rename", {"old": "научен", "new": "друг"}), ("rename", {"old": "научен", "new": "папка"}),
                           ("merge", {"tags": list(SOURCES), "into": "дума"}), ("merge", {"tags": ["дума", "папка"], "into": "съвсем нов"}),
                           ("delete", {"tag": "призовка"}), ("delete", {"tags": list(SOURCES)})):
            files = self.files()
            step = self.ok(f"/api/tags/{path}", body)["undo"]
            self.assertNotEqual(self.state()[:5], before[:5], body)
            self.assertEqual(self.files(), files, "the texts are not touched")
            self.ok("/api/undo", {"id": step})
            self.assertEqual(self.state(), before, body)
        # and a new run after it gives the same as if nothing had happened
        autotag.retag(self.c, self.model)
        self.assertEqual(self.state(), before)

    def test_undo_after_a_run_in_the_background(self):
        before = self.state()
        self.ok("/api/tags/delete", {"tags": list(SOURCES)})
        autotag.retag(self.c, self.model)
        self.ok("/api/undo", {})
        autotag.retag(self.c, self.model)
        self.assertEqual(self.state(), before)

    def test_undo_keeps_a_rule_added_meanwhile(self):
        self.ok("/api/tags/delete", {"tag": "правило"})
        self.ok("/api/rules", {"words": "вода", "tag": "вода"})  # it takes the free number
        self.ok("/api/undo", {})
        self.assertEqual({(r["words"], r["tag"]) for r in self.ok("/api/rules")}, {("вода", "вода"), ("електромер", "правило")})


class ScreenTest(Manager):
    def setUp(self):
        super().setUp()
        db.set_settings(self.c, {"folder_enabled": "0"})

    def opus(self, *names, tags, by="Opus-5.6"):
        for n in names:
            write_md(self.c, self.pics / n, f"source: x\ntags: {tags}\ntags_by: {by}", "текст")
        ocr.sync_files(self.c)
        autotag.retag(self.c)

    def test_what_is_shown_for_a_tag(self):
        a, b, c = self.ids
        self.opus("a.jpg", "b.jpg", tags="дело")
        db.add_tags(self.c, [c], ["вила"])
        db.confirm_auto(self.c, [a], ["дело"])
        got = self.tags()
        self.assertEqual({k: got["дело"][k] for k in ("count", "auto", "gone")}, {"count": 2, "auto": 1, "gone": 0})
        self.assertEqual([t["id"] for t in got["дело"]["thumbs"]], [b, a])  # the one that waits is first
        self.assertEqual([t["id"] for t in got["вила"]["thumbs"]], [c])

    def test_at_most_four_small_photos_and_none_that_is_gone(self):
        for i in range(4):
            make_img(self.pics / f"n{i}.jpg", (9, 9, i), (30 + i, 30))
        (self.pics / "a.jpg").unlink()
        db.add_tags(self.c, self.ids, ["вила"])
        self.ok("/api/scan", {})
        db.add_tags(self.c, [self.id_of(self.c, f"n{i}.jpg") for i in range(4)], ["вила"])
        t = self.tags()["вила"]
        self.assertEqual((t["count"], t["gone"], len(t["thumbs"])), (7, 1, 4))
        self.assertNotIn(self.ids[0], [x["id"] for x in t["thumbs"]] + [x["id"] for x in self.ok("/api/tags/photos?tag=" + quote("вила"))])

    def test_new_from_opus(self):
        new = lambda: {n for n, t in self.tags().items() if t["new"]}
        self.opus("a.jpg", "b.jpg", tags="дело, договор, сметка, съд")
        self.assertEqual(new(), {"дело", "договор", "сметка", "съд"})
        db.confirm_auto(self.c, [self.ids[0]], ["дело"])          # the user uses it
        ocr.set_rule(self.c, "сметка", "сметка")                  # and has it in a rule
        self.ok("/api/tags/rename", {"old": "съд", "new": "съдилище"})  # and gave this one its name
        autotag.retag(self.c)
        self.assertEqual(new(), {"договор"})
        self.opus("a.jpg", "b.jpg", tags="договор", by="Друг")
        self.assertEqual(new(), set())

    def test_the_photos_of_a_tag_say_why(self):
        a, b, c = self.ids
        self.opus("a.jpg", "b.jpg", tags="дело")
        db.confirm_auto(self.c, [a], ["дело"])
        db.add_tags(self.c, [c], ["дело"])
        got = {p["id"]: p for p in self.ok("/api/tags/photos?tag=" + quote("дело"))}
        self.assertEqual(set(got), {a, b, c})
        self.assertEqual([got[i]["auto"] for i in (a, b, c)], [False, True, False])
        self.assertEqual([got[i]["confirmed"] for i in (a, b, c)], [True, False, False])
        self.assertIn("Opus-5.6", got[b]["info"]["note"])
        self.assertIn("Opus-5.6", got[a]["info"]["note"])
        self.assertEqual(self.ok("/api/tags/photos?tag=" + quote("няма")), [])

    def test_removing_and_confirming_touch_exactly_these_photos(self):
        for i in range(5):
            make_img(self.pics / f"n{i}.jpg", (9, 9, i), (30 + i, 30))
        self.ok("/api/scan", {})
        ids = [r[0] for r in self.c.execute("SELECT id FROM images ORDER BY id")]
        with self.c:
            for name in ("дело", "друг"):
                self.c.executemany("INSERT INTO image_tags VALUES (?, ?, 'auto', 0.8, 'x', NULL)", [(i, db._tag_id(self.c, name)) for i in ids[:7]])
        wrong, rest, outside = ids[:2], ids[2:6], ids[6:]  # one more has the tag and was not on the screen
        before = self.state()
        self.ok("/api/tags/remove", {"ids": wrong, "tags": ["дело"]})
        self.ok("/api/tags/confirm", {"ids": rest, "tags": ["дело"]})
        rows = lambda name: {r[0]: r[1] for r in self.c.execute(
            "SELECT it.image_id, it.source FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE t.name = ?", (name,))}
        self.assertEqual(rows("дело"), {**dict.fromkeys(rest, "manual"), outside[0]: "auto"})
        self.assertEqual(rows("друг"), dict.fromkeys(ids[:7], "auto"))
        self.assertEqual([r[0] for r in self.c.execute("SELECT image_id FROM rejected ORDER BY 1")], wrong)
        self.ok("/api/undo", {})
        self.ok("/api/undo", {})
        self.assertEqual(self.state(), before)

    def test_how_many_photos_an_action_touches(self):
        a, b, c = self.ids
        self.opus("a.jpg", "b.jpg", tags="дело")
        db.add_tags(self.c, [b, c], ["вила"])
        self.assertEqual(self.ok("/api/tags/affected", {"tags": ["дело", "вила"]}), {"photos": 3, "manual": 2, "away": 0})
        self.assertEqual(self.ok("/api/tags/affected", {"tags": ["дело"]}), {"photos": 2, "manual": 0, "away": 0})

    def test_photos_outside_the_open_folders_are_counted_apart(self):
        """The action reaches them too, so the page says how many they are."""
        make_img(self.pics / "Друга" / "d.jpg", "blue")
        self.ok("/api/scan", {})
        ids = [r[0] for r in self.c.execute("SELECT id FROM images ORDER BY id")]
        db.add_tags(self.c, ids, ["вила"])
        self.assertEqual((self.tags()["вила"]["count"], self.tags()["вила"]["away"]), (4, 0))
        self.session.folders = [str(self.pics / "Друга")]
        self.assertEqual((self.tags()["вила"]["count"], self.tags()["вила"]["away"]), (4, 3))
        self.assertEqual(self.ok("/api/tags/affected", {"tags": ["вила", "няма"]}), {"photos": 4, "manual": 4, "away": 3})
        with self.c:
            self.c.execute("UPDATE images SET missing = 1 WHERE id = ?", (ids[0],))
        self.assertEqual({k: self.tags()["вила"][k] for k in ("count", "gone", "away")}, {"count": 4, "gone": 1, "away": 2})

    def test_mistakes_are_refused(self):
        db.add_tags(self.c, self.ids, ["вила"])
        before = self.state()
        for path, body in (("merge", {"tags": ["вила"], "into": " "}), ("merge", {"tags": [], "into": "x"}), ("merge", {"tags": "вила", "into": "x"}),
                           ("merge", {"tags": [1], "into": "x"}), ("delete", {"tags": []}), ("delete", {}), ("delete", {"tags": [None]}), ("affected", {})):
            self.assertEqual(self.ask(f"/api/tags/{path}", body)[0], 400, body)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.ask("/api/undo", {})[0], 400)  # nothing was done, so there is nothing to take back


if __name__ == "__main__":
    unittest.main()
