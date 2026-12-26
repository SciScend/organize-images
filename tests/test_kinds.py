"""Photo, document or other: deciding it, choosing it by hand, the switch, and different tagging rules."""

import io
import json
import os
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from gallery import autotag, backup, db, kinds, ocr
from test_autotag import MODELS
from test_safety import Base, Server

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


class LightModel:
    """White images are documents, dark ones are photos and yellow ones are other; grey ones are not
    clear, and pale yellow ones are between a document and other."""

    name = "light"
    scale = 100.0

    def embed_texts(self, texts):
        return np.array([[0, 1, 0] if t in kinds.DOCUMENTS else [0, 0, 1] if t in kinds.OTHERS else [1, 0, 0] for t in texts], np.float32)

    def embed_images(self, images):
        r, g, b = np.array([np.asarray(im, np.float32).mean(axis=(0, 1)) / 255 * np.pi / 2 for im in images]).T
        return np.stack([np.cos(g) * np.cos(r - b), np.sin(g) * np.cos(r - b), np.sin(r - b)], axis=1).astype(np.float32)

    def load_image(self, path):
        return Image.open(path).convert("RGB")

    def probs(self, iv, tv):
        return np.ones((len(iv), len(tv)))  # it sees every word of the vocabulary everywhere


LIGHT = {"dark": (20,) * 3, "gray": (128,) * 3, "white": (245,) * 3, "yellow": (255, 255, 0), "pale": (255, 255, 126)}


class KindBase(Base):
    def library(self, **images):
        """name=(light, text or None)"""
        self.pics = self.base / "pics"
        self.pics.mkdir()
        for i, (n, (light, _)) in enumerate(images.items()):
            Image.new("RGB", (40 + i, 40), LIGHT[light]).save(self.pics / f"{n}.png")
        c = self.conn()
        db.set_settings(c, {"folder_enabled": "0"})
        db.scan_root(c, db.add_root(c, str(self.pics)))
        with c:
            c.execute("DELETE FROM vocab")
            for n, (_, text) in images.items():
                if text is not None:
                    c.execute("INSERT INTO ocr(image_id, mtime, text, norm) SELECT id, mtime, ?, ? FROM images WHERE name = ?",
                              (text, ocr.normalize(text), f"{n}.png"))
        self.model = LightModel()
        autotag.embed_pending(c, self.model)
        self.at = {n: self.id_of(c, f"{n}.png") for n in images}
        return c

    def kinds(self, c):
        return {n: c.execute("SELECT kind FROM images WHERE id = ?", (i,)).fetchone()[0] for n, i in self.at.items()}


class DecideTest(KindBase):
    def test_decide(self):
        # between a document and a photo; look: the scores as (document, photo, other)
        for margin, text, want in ((5, None, "document"), (5, 0, "document"), (-5, None, "photo"), (-5, 200, "photo"), (-5, 500, "document"),
                                   (-9, 5000, "photo"), (1, None, "document"), (-1, None, "photo"), (1, 20, "photo"), (2.5, 0, "document"), (-1, 150, "document"),
                                   (None, None, "photo"), (None, 150, "document"), (None, 20, "photo")):
            look = None if margin is None else (10 + margin, 10, 0)
            self.assertEqual(kinds.decide(look, text), want, (margin, text))

    def test_decide_other(self):
        for look, text, want in (
                ((6, 4, 11), 0, "other"), ((6, 4, 11), None, "other"), ((6, 4, 11), 5000, "other"),  # a card
                ((8, 9, 11), 0, "other"), ((8, 9.5, 11), 0, "photo"), ((5, 13, 7), None, "photo"),  # a small lead over a photo
                ((13, 9, 15), 120, "other"), ((13, 9, 15), 800, "document"), ((13, 9, 15), None, "document"),  # a screen
                ((14, 9, 13), 20, "document"), ((15, 10, 10), 0, "document"), ((15, 10, 14.9), 0, "document")):  # by hand: nothing is read
            self.assertEqual(kinds.decide(look, text), want, (look, text))

    def test_three_kinds_from_the_model(self):
        c = self.library(sea=("dark", None), page=("white", None), note=("white", ""), card=("yellow", None),
                         message=("pale", "грешка"), article=("pale", "а" * 900), unread=("pale", None))
        want = {"sea": "photo", "page": "document", "note": "document", "card": "other", "message": "other", "article": "document", "unread": "document"}
        kinds.classify(c, self.model)
        self.assertEqual(self.kinds(c), want)
        self.assertEqual((kinds.classify(c, self.model), kinds.classify(c)), (0, 0))
        self.assertEqual(kinds.counts(c), {"all": 7, "photo": 1, "document": 4, "other": 2})

    def test_a_library_with_two_kinds(self):
        c = self.library(card=("yellow", None), mine=("yellow", None), page=("white", None))
        with c:  # as the older version left it
            c.execute("UPDATE images SET kind = 'document', kind_by = 'auto'")
            c.execute("UPDATE images SET kind_by = 'manual' WHERE id = ?", (self.at["mine"],))
        self.assertEqual(kinds.classify(c, self.model), 1)
        self.assertEqual(self.kinds(c), {"card": "other", "mine": "document", "page": "document"})

    def test_the_model_and_the_text_decide(self):
        c = self.library(sea=("dark", None), page=("white", None), unclear=("gray", "а" * 150), sign=("gray", "вход"))
        kinds.classify(c, self.model)
        self.assertEqual(self.kinds(c), {"sea": "photo", "page": "document", "unclear": "document", "sign": "photo"})
        self.assertEqual(kinds.classify(c, self.model), 0)
        self.assertEqual(kinds.classify(c), 0)  # without the model its decisions stay

    def test_the_choice_of_the_user_stays(self):
        c = self.library(sea=("dark", None), page=("white", None))
        kinds.classify(c, self.model)
        kinds.set_kind(c, [self.at["sea"]], "document")
        kinds.set_kind(c, [self.at["page"]], "photo")
        for model in (self.model, None):
            kinds.classify(c, model)
            autotag.retag(c, self.model)
            self.assertEqual(self.kinds(c), {"sea": "document", "page": "photo"})
        os.utime(self.pics / "sea.png", (5, 5))  # also when the file changes
        db.scan_root(c, str(self.pics))
        autotag.embed_pending(c, self.model)
        kinds.classify(c, self.model)
        self.assertEqual(self.kinds(c)["sea"], "document")
        kinds.set_kind(c, [self.at["sea"]], "auto")
        kinds.classify(c, self.model)
        self.assertEqual(self.kinds(c)["sea"], "photo")
        with self.assertRaises(ValueError):
            kinds.set_kind(c, [1], "video")


class RulesTest(KindBase):
    LEASE = "договор за наем между наемодател и наемател месечен наем депозит"

    def tags(self, c):
        return {n: {(t, i["source"]) for t, i in db.tags_for(c, [k])[k]["info"].items()} for n, k in self.at.items()}

    def test_each_kind_has_its_own_sources(self):
        page = lambda i: ("white", self.LEASE + f" апартамент номер дума{i}")
        c = self.library(l1=page(1), l2=page(2), l3=page(3), l4=page(4), bill=("white", "сметка за електроенергия киловатчаса"),
                         s1=("dark", None), s2=("dark", None), s3=("dark", None), s4=("dark", None), poster=("dark", self.LEASE))
        db.set_vocab(c, "предмет", "a photo of a thing")
        ocr.set_rule(c, "електроенергия", "ток")
        ocr.set_rule(c, "депозит", "пари")
        db.add_tags(c, [self.at[n] for n in ("l1", "l2", "l3")], ["наем"])
        db.add_tags(c, [self.at[n] for n in ("s1", "s2", "s3")], ["море"])
        kinds.classify(c, self.model)
        mine = [tuple(r) for r in c.execute("SELECT * FROM image_tags WHERE source = 'manual' ORDER BY 1, 2")]
        autotag.retag(c, self.model)
        got = self.tags(c)
        self.assertEqual(got["l4"], {("наем", "text"), ("пари", "text")})
        self.assertEqual(got["bill"], {("ток", "text")})  # it looks like the leases, and is not one
        self.assertEqual(got["s4"], {("предмет", "auto"), ("море", "auto")})
        # a photo learns from its looks; a rule still works on its text
        self.assertEqual(got["poster"], {("предмет", "auto"), ("море", "auto"), ("пари", "text")})
        self.assertEqual([tuple(r) for r in c.execute("SELECT * FROM image_tags WHERE source = 'manual' ORDER BY 1, 2")], mine)
        # switched off, everything is as it was before
        db.set_settings(c, {"by_kind_enabled": "0"})
        autotag.retag(c, self.model)
        self.assertEqual(self.tags(c)["bill"], {("ток", "text"), ("предмет", "auto"), ("наем", "auto")})

    def test_other_images_have_all_sources(self):
        lease = lambda i: self.LEASE + f" апартамент номер дума{i}"
        c = self.library(**{f"o{i}": ("yellow", lease(i)) for i in range(1, 5)}, card=("yellow", None), l1=("white", lease(9)),
                         bill=("white", "сметка за електроенергия киловатчаса"), s1=("dark", None))
        db.set_settings(c, {"folder_enabled": "1"})
        db.set_vocab(c, "предмет", "a photo of a thing")
        ocr.set_rule(c, "депозит", "пари")
        db.add_tags(c, [self.at[n] for n in ("o1", "o2", "o3")], ["наем"])
        kinds.classify(c, self.model)
        autotag.retag(c, self.model)
        got = self.tags(c)
        # the text is a stronger reason than the looks for the same tag
        self.assertEqual(got["o4"], {("предмет", "auto"), ("наем", "text"), ("пари", "text"), ("pics", "folder")})
        self.assertEqual(got["card"], {("предмет", "auto"), ("наем", "auto"), ("pics", "folder")})
        self.assertEqual(got["l1"], {("наем", "text"), ("пари", "text"), ("pics", "folder")})
        self.assertEqual(got["s1"], {("предмет", "auto"), ("pics", "folder")})

    def test_what_goes_away_is_counted_once(self):
        c = self.library(page=("white", None), sea=("dark", None))
        db.set_vocab(c, "предмет", "a photo of a thing")
        dropped = lambda: (c.execute("SELECT value FROM settings WHERE key = 'by_kind_dropped'").fetchone() or [None])[0]
        autotag.retag(c, self.model)  # as the older version left it
        self.assertIsNone(dropped())
        self.assertIn(("предмет", "auto"), self.tags(c)["page"])
        kinds.classify(c, self.model)
        autotag.retag(c, self.model)
        self.assertEqual((dropped(), self.tags(c)["page"]), ("1", set()))
        autotag.retag(c, self.model)
        self.assertEqual(dropped(), "1")

    def test_a_document_without_a_tag_is_read(self):
        c = self.library(page=("white", None), sea=("dark", None))
        db.set_settings(c, {"ocr_enabled": "1"})
        self.assertEqual(ocr.pending(c), [])
        kinds.classify(c, self.model)
        self.assertEqual([r["id"] for r in ocr.pending(c)], [self.at["page"]])

    def test_the_text_of_other_images_is_read(self):
        c = self.library(card=("yellow", None), unclear=("pale", None), sea=("dark", None))
        db.set_settings(c, {"ocr_enabled": "1", "ocr_scope": "tags"})
        kinds.classify(c, self.model)
        with mock.patch.object(ocr, "read_text", lambda path, rotation: "честита коледа"):
            self.assertEqual(ocr.run_pending(c), 2)
        kinds.classify(c, self.model)
        self.assertEqual(self.kinds(c), {"card": "other", "unclear": "other", "sea": "photo"})
        self.assertEqual({i["id"] for i in db.search(c, "коледа", kind="other")["items"]}, {self.at["card"], self.at["unclear"]})

    def test_a_corrected_text_stays(self):
        c = self.library(card=("yellow", None))
        db.set_settings(c, {"ocr_enabled": "1"})
        f = Path(ocr.save_text(c, self.at["card"], "Честита Коледа", True)["file"])
        was = f.read_bytes()
        kinds.classify(c, self.model)
        self.assertEqual((ocr.sync_files(c), ocr.pending(c), self.kinds(c)), (0, [], {"card": "other"}))
        self.assertEqual((f.read_bytes(), ocr.text_of(c, self.at["card"])["text"]), (was, "Честита Коледа"))
        self.assertIn(b"edited: true", was)


class SwitchTest(Server):
    def test_switch_counts_and_hand_change(self):
        a, b, d = self.ids
        db.add_tags(self.c, [a, b], ["вила"])
        db.add_tags(self.c, [d], ["договор"])
        self.assertEqual(self.ok("/api/kinds"), {"all": 3, "photo": 3, "document": 0, "other": 0})
        r = self.ok("/api/kind", {"ids": [d], "kind": "document"})
        self.assertEqual(r["kinds"], {str(d): {"kind": "document", "kind_by": "manual"}})
        n = self.ok("/api/kinds")
        self.assertEqual((n["all"], n["photo"] + n["document"]), (3, 3))
        self.assertEqual([i["id"] for i in self.ok("/api/images?kind=document")["items"]], [d])
        self.assertEqual({t["name"] for t in self.ok("/api/tags?kind=document")}, {"договор"})
        self.assertEqual({t["name"] for t in self.ok("/api/tags?kind=photo")}, {"вила"})
        self.assertEqual(self.ok("/api/counts?kind=photo")["all"], 2)
        r = self.ok("/api/undo", {"id": r["undo"]})
        self.assertEqual(r["kinds"][str(d)], {"kind": "photo", "kind_by": ""})
        self.assertEqual(self.ask("/api/images?kind=video")[0], 400)
        self.assertEqual(self.ask("/api/kind", {"ids": [a], "kind": "video"})[0], 400)
        self.assertEqual(self.ask("/api/undo", {})[0], 400)

    def test_other_in_the_switch_undo_and_export(self):
        a, b, d = self.ids
        db.add_tags(self.c, [b], ["картичка"])
        self.ok("/api/kind", {"ids": [a], "kind": "document"})
        step = self.ok("/api/kind", {"ids": [a, b], "kind": "other"})
        self.assertEqual(step["kinds"], {str(i): {"kind": "other", "kind_by": "manual"} for i in (a, b)})
        self.assertEqual(self.ok("/api/kinds"), {"all": 3, "photo": 1, "document": 0, "other": 2})
        self.assertEqual({i["id"] for i in self.ok("/api/images?kind=other")["items"]}, {a, b})
        self.assertEqual([t["name"] for t in self.ok("/api/tags?kind=other")], ["картичка"])
        self.assertEqual(self.ok("/api/counts?kind=other")["all"], 2)
        with zipfile.ZipFile(io.BytesIO(backup.export(self.c))) as z:
            images = json.loads(z.read("gallery.json"))["images"]
        self.assertEqual(sorted(i["kind"] for i in images), ["other", "other", "photo"])
        r = self.ok("/api/undo", {"id": step["undo"]})
        self.assertEqual(r["kinds"], {str(a): {"kind": "document", "kind_by": "manual"}, str(b): {"kind": "photo", "kind_by": ""}})
        self.assertEqual(self.ok("/api/kinds"), {"all": 3, "photo": 2, "document": 1, "other": 0})

    def test_without_the_model_the_text_decides(self):
        ocr.save_text(self.c, self.ids[0], "дълъг текст " * 20, True)
        self.session.open(str(self.pics))
        self.session._thread.join()
        self.assertEqual(self.ok("/api/kinds")["document"], 1)
        self.ok("/api/kind", {"ids": self.ids, "kind": "photo"})
        self.ok("/api/kind", {"ids": self.ids, "kind": "auto"})
        self.assertEqual(self.ok("/api/kinds")["document"], 1)


@unittest.skipUnless((MODELS / "models--google--siglip2-base-patch16-224").exists() and FONT.exists(), "model not downloaded")
class RealModelTest(unittest.TestCase):
    def test_page_and_scene(self):
        from gallery.ai import get_model

        page = Image.new("RGB", (600, 800), "white")
        d = ImageDraw.Draw(page)
        for y in range(60, 700, 30):
            d.text((50, y), "Договор за наем между страните, срок една година", font=ImageFont.truetype(str(FONT), 18), fill="black")
        scene = Image.linear_gradient("L").resize((800, 600)).convert("RGB")
        ImageDraw.Draw(scene).ellipse((500, 80, 600, 180), fill="orange")
        m = get_model(cache_dir=MODELS)
        look = kinds.looks(m, m.embed_images([page, scene]))
        self.assertGreater(look[0][0] - max(look[0][1:]), kinds.SURE)
        self.assertGreater(look[1][1], max(look[1][0], look[1][2]))

    def test_card_and_settings(self):
        from gallery.ai import get_model

        font = lambda size: ImageFont.truetype(str(FONT), size)
        card = Image.new("RGB", (600, 800), "#a01020")
        d = ImageDraw.Draw(card)
        for i, y in enumerate((180, 280, 380)):  # a tree under a star
            d.polygon([(300, y - 100), (300 - 80 - 40 * i, y + 60), (300 + 80 + 40 * i, y + 60)], fill="#107030")
        d.rectangle((275, 440, 325, 500), fill="#603010")
        d.ellipse((275, 50, 325, 100), fill="gold")
        for x, y in ((60, 90), (520, 140), (90, 330), (500, 400), (70, 520), (540, 560)):
            d.ellipse((x, y, x + 16, y + 16), fill="white")
        d.text((300, 600), "Весела Коледа!", font=font(56), fill="gold", anchor="mm")
        screen = Image.new("RGB", (450, 900), "#f4f4f6")
        d = ImageDraw.Draw(screen)
        d.text((24, 30), "Настройки", font=font(30), fill="black")
        for i, name in enumerate(("Звук", "Екран", "Батерия", "Мрежа", "Поверителност", "Език")):
            y = 110 + i * 100
            d.rounded_rectangle((16, y, 434, y + 84), 14, fill="white")
            d.text((40, y + 26), name, font=font(24), fill="black")
            d.rounded_rectangle((350, y + 24, 414, y + 58), 17, fill="#30a050" if i % 2 else "#c0c0c0")
            d.ellipse((382, y + 26, 412, y + 56), fill="white")
        m = get_model(cache_dir=MODELS)
        look = kinds.looks(m, m.embed_images([card, screen]))
        self.assertEqual([kinds.decide(s, 40) for s in look], ["other", "other"], look)


if __name__ == "__main__":
    unittest.main()
