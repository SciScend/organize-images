"""Photo or document: deciding it, choosing it by hand, the switch, and different tagging rules."""

import os
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from gallery import autotag, db, kinds, ocr
from test_autotag import MODELS
from test_safety import Base, Server

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


class LightModel:
    """White images are documents and dark ones are photos; grey ones are not clear."""

    name = "light"
    scale = 100.0

    def embed_texts(self, texts):
        up = np.array([[0.0, 1.0] if t in kinds.DOCUMENTS else [1.0, 0.0] for t in texts], np.float32)
        return up

    def embed_images(self, images):
        a = np.array([np.asarray(im, np.float32).mean() / 255 * np.pi / 2 for im in images])
        return np.stack([np.cos(a), np.sin(a)], axis=1).astype(np.float32)

    def load_image(self, path):
        return Image.open(path).convert("RGB")

    def probs(self, iv, tv):
        return np.ones((len(iv), len(tv)))  # it sees every word of the vocabulary everywhere


LIGHT = {"dark": 20, "gray": 128, "white": 245}


class KindBase(Base):
    def library(self, **images):
        """name=(light, text or None)"""
        self.pics = self.base / "pics"
        self.pics.mkdir()
        for i, (n, (light, _)) in enumerate(images.items()):
            Image.new("RGB", (40 + i, 40), (LIGHT[light],) * 3).save(self.pics / f"{n}.png")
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
        for margin, text, want in ((5, None, "document"), (5, 0, "document"), (-5, None, "photo"), (-5, 200, "photo"), (-5, 500, "document"),
                                   (-9, 5000, "photo"), (1, None, "document"), (-1, None, "photo"), (1, 20, "photo"), (-1, 150, "document"),
                                   (None, None, "photo"), (None, 150, "document"), (None, 20, "photo")):
            self.assertEqual(kinds.decide(margin, text), want, (margin, text))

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


class SwitchTest(Server):
    def test_switch_counts_and_hand_change(self):
        a, b, d = self.ids
        db.add_tags(self.c, [a, b], ["вила"])
        db.add_tags(self.c, [d], ["договор"])
        self.assertEqual(self.ok("/api/kinds"), {"all": 3, "photo": 3, "document": 0})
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
        margin = kinds.margins(m, m.embed_images([page, scene]))
        self.assertGreater(margin[0], kinds.SURE)
        self.assertLess(margin[1], 0)


if __name__ == "__main__":
    unittest.main()
