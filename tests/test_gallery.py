import http.client
import json
import os
import re
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from PIL import Image

from gallery import db
from gallery.server import STATIC, STATIC_TYPES, serve


def make_img(path: Path, color="red", size=(64, 48)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


class GalleryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.pics = base / "Снимки"
        make_img(self.pics / "Вила" / "IMG_001.jpg")
        make_img(self.pics / "Вила" / "IMG_002.png", "blue")
        make_img(self.pics / "Апартамент" / "баня.jpg", "green")
        make_img(self.pics / ".скрита" / "x.jpg")
        (self.pics / "бележка.txt").write_text("не е снимка")
        (self.pics / "счупена.jpg").write_bytes(b"not an image")
        self.conn = db.connect(base / "g.db")
        self.root = db.add_root(self.conn, str(self.pics))
        self.stats = db.scan_root(self.conn, self.root)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def ids(self, q="", **kw):
        return {it["name"] for it in db.search(self.conn, q, **kw)["items"]}

    def id_of(self, name):
        return self.conn.execute("SELECT id FROM images WHERE name = ?", (name,)).fetchone()[0]

    def test_scan_skips_hidden_and_broken(self):
        self.assertEqual(self.stats["added"], 3)
        self.assertEqual(self.ids(), {"IMG_001.jpg", "IMG_002.png", "баня.jpg"})

    def test_rescan_is_idempotent(self):
        s = db.scan_root(self.conn, self.root)
        self.assertEqual((s["added"], s["updated"], s["missing"]), (0, 0, 0))

    def test_tag_search_with_bulgarian_forms(self):
        db.add_tags(self.conn, [self.id_of("баня.jpg")], ["Бойлер", " #баня "])
        self.assertEqual(self.ids("бойлер"), {"баня.jpg"})
        self.assertEqual(self.ids("БОЙЛ"), {"баня.jpg"})       # prefix, case-insensitive
        self.assertEqual(self.ids("бойлерът"), {"баня.jpg"})   # definite article
        self.assertEqual(self.ids("бойлери"), {"баня.jpg"})    # plural

    def test_folder_name_is_searchable(self):
        # "снимки на вилата": the folder is called "Вила", no tags needed
        self.assertEqual(self.ids("вилата"), {"IMG_001.jpg", "IMG_002.png"})

    def test_and_and_exclusion(self):
        db.add_tags(self.conn, [self.id_of("IMG_001.jpg"), self.id_of("баня.jpg")], ["бойлер"])
        self.assertEqual(self.ids("бойлер вила"), {"IMG_001.jpg"})
        self.assertEqual(self.ids("бойлер -вила"), {"баня.jpg"})

    def test_phrase_tag(self):
        db.add_tags(self.conn, [self.id_of("IMG_002.png")], ["стара къща"])
        self.assertEqual(self.ids('"стара къща"'), {"IMG_002.png"})
        self.assertEqual(self.ids("къщата"), {"IMG_002.png"})

    def test_untagged_filter(self):
        db.add_tags(self.conn, [self.id_of("IMG_001.jpg")], ["вила"])
        self.assertEqual(self.ids(untagged=True), {"IMG_002.png", "баня.jpg"})

    def test_remove_and_rename(self):
        a, b = self.id_of("IMG_001.jpg"), self.id_of("IMG_002.png")
        db.add_tags(self.conn, [a], ["вилла"])
        db.add_tags(self.conn, [b], ["вила"])
        db.rename_tag(self.conn, "вилла", "вила")  # merge a typo into the real tag
        self.assertEqual(db.tag_counts(self.conn), [{"name": "вила", "count": 2, "auto": 0}])
        db.remove_tags(self.conn, [a, b], ["вила"])
        self.assertEqual(db.tag_counts(self.conn), [])

    def test_moved_file_keeps_tags(self):
        img = self.id_of("баня.jpg")
        db.add_tags(self.conn, [img], ["бойлер"])
        os.rename(self.pics / "Апартамент" / "баня.jpg", self.pics / "Вила" / "баня.jpg")
        s = db.scan_root(self.conn, self.root)
        self.assertEqual(s["moved"], 1)
        hit = db.search(self.conn, "бойлер")["items"]
        self.assertEqual([(h["id"], h["path"].endswith("Вила/баня.jpg")) for h in hit], [(img, True)])

    def test_deleted_file_hidden(self):
        os.remove(self.pics / "Вила" / "IMG_001.jpg")
        self.assertEqual(db.scan_root(self.conn, self.root)["missing"], 1)
        self.assertNotIn("IMG_001.jpg", self.ids())

    def test_view_counts_match_the_filters(self):
        self.assertEqual(db.view_counts(self.conn), {"all": 3, "untagged": 3, "review": 0, "sure": 0, "check": 0, "check_text": 0, "duplicates": 0})
        a, b = self.id_of("IMG_001.jpg"), self.id_of("IMG_002.png")
        db.add_tags(self.conn, [a], ["вила"])
        with self.conn:
            self.conn.execute("INSERT INTO image_tags(image_id, tag_id, source) VALUES (?, ?, 'auto')",
                              (b, db._tag_id(self.conn, "море")))
            self.conn.execute("INSERT INTO ocr(image_id, mtime, text, norm, review) VALUES (?, 0, 'т', 'т', 1)", (a,))
        counts = db.view_counts(self.conn)
        self.assertEqual(counts, {"all": 3, "untagged": 1, "review": 1, "sure": 0, "check": 1, "check_text": 1, "duplicates": 0})
        for view in ("untagged", "review", "check_text"):
            self.assertEqual(counts[view], db.search(self.conn, **{view: True})["total"])
        os.remove(self.pics / "Вила" / "IMG_001.jpg")
        db.scan_root(self.conn, self.root)
        self.assertEqual(db.view_counts(self.conn), {"all": 2, "untagged": 1, "review": 1, "sure": 0, "check": 1, "check_text": 0, "duplicates": 0})


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.pics = base / "pics"
        make_img(self.pics / "a.jpg", size=(1200, 800))
        self.httpd = serve(base / "g.db", base / "thumbs", "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None):
        req = urllib.request.Request(self.url + path)
        if body is not None:
            req.data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req) as r:
            return r.headers.get("Content-Type"), r.read()

    def test_end_to_end(self):
        ctype, html = self.call("/")
        self.assertIn("text/html", ctype)
        self.assertIn("Галерия".encode(), html)
        _, raw = self.call("/api/roots", {"path": str(self.pics)})
        self.assertEqual(json.loads(raw)["stats"]["added"], 1)
        items = json.loads(self.call("/api/images")[1])["items"]
        iid = items[0]["id"]
        self.call("/api/tags/add", {"ids": [iid], "tags": "бойлер, вила"})
        found = json.loads(self.call("/api/images?q=" + urllib.parse.quote("вилата"))[1])
        self.assertEqual(found["items"][0]["tags"], ["бойлер", "вила"])
        self.assertEqual(found["items"][0]["auto"], [])
        ctype, thumb = self.call(f"/thumb/{iid}")
        self.assertEqual(ctype, "image/jpeg")
        from io import BytesIO
        self.assertLessEqual(max(Image.open(BytesIO(thumb)).size), 480)
        ctype, _ = self.call(f"/image/{iid}")
        self.assertEqual(ctype, "image/jpeg")
        # turning serves a turned copy and thumbnail; the file itself is untouched
        before = (self.pics / "a.jpg").read_bytes()
        _, raw = self.call("/api/rotate", {"ids": [iid], "degrees": 90})
        self.assertEqual(json.loads(raw)["rotation"], {str(iid): 90})
        self.assertEqual(Image.open(BytesIO(self.call(f"/image/{iid}")[1])).size, (800, 1200))
        self.assertEqual(Image.open(BytesIO(self.call(f"/thumb/{iid}")[1])).size, (320, 480))
        self.assertEqual((self.pics / "a.jpg").read_bytes(), before)
        items = json.loads(self.call("/api/images")[1])["items"]
        self.assertEqual(items[0]["rotation"], 90)
        with self.assertRaises(urllib.error.HTTPError):
            self.call("/image/999")

    def raw(self, path, host=None):
        """Send the path exactly as given, without the clean-up urllib does."""
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        c.putrequest("GET", path, skip_host=host is not None)
        if host is not None:
            c.putheader("Host", host)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, r.headers.get("Content-Type"), body

    def test_static_files(self):
        for f in sorted(STATIC.iterdir()):
            status, ctype, body = self.raw("/static/" + f.name)
            self.assertEqual((status, ctype), (200, STATIC_TYPES[f.suffix]), f.name)
            self.assertEqual(body, f.read_bytes())

    def test_static_never_leaves_its_folder(self):
        for path in ("/static/", "/static", "/static/../server.py", "/static/..%2fserver.py", "/static/%2e%2e/server.py",
                     "/static//etc/passwd", "/static/./index.html", "/static/x/../index.html", "/static/none.css"):
            status, ctype, body = self.raw(path)
            self.assertEqual((status, json.loads(body)), (404, {"error": "Няма такъв файл"}), path)

    def test_page_loads_only_its_own_files(self):
        """Every file the page names exists, and nothing comes from the network."""
        for f in STATIC.iterdir():
            if f.suffix not in (".html", ".css", ".js"):
                continue
            text = f.read_text("utf-8")
            for name in re.findall(r"/static/([\w.-]+)", text):
                self.assertTrue((STATIC / name).is_file(), f"{f.name}: {name}")
            urls = set(re.findall(r"(?:https?:)?//[\w-]+\.[\w./-]+", text)) - {"http://www.w3.org/2000/svg"}
            self.assertEqual(urls, set(), f.name)

    def test_every_used_icon_exists(self):
        have = set(re.findall(r'<symbol id="i-([\w-]+)"', (STATIC / "icons.svg").read_text("utf-8")))
        for f in STATIC.iterdir():
            if f.suffix in (".html", ".js"):
                text = f.read_text("utf-8")
                used = set(re.findall(r'href="#i-([\w-]+)"|\bicon(?:\(|: )"([\w-]+)"', text))
                self.assertEqual({a or b for a, b in used} - have, set(), f.name)

    def test_the_icons_are_in_the_page(self):
        """So that they are seen also when the program has stopped."""
        icons = (STATIC / "icons.svg").read_text("utf-8")
        for path in ("/", "/start"):
            html = self.call(path)[1].decode()
            self.assertIn(icons, html, path)
            self.assertNotIn("<!-- icons.svg -->", html)
        for f in STATIC.iterdir():
            if f.suffix in (".html", ".js"):
                self.assertNotIn("icons.svg#", f.read_text("utf-8"), f.name)

    def test_colors_live_only_in_the_variables(self):
        """docs/ui-design.md: a new color goes into both :root blocks of ui.css, nowhere else."""
        color = re.compile(r"#[0-9a-fA-F]{3,8}\b(?![\w-])|\b(?:rgb|rgba|hsl|hsla|oklch)\(")
        names = []
        for f in STATIC.iterdir():
            if f.suffix not in (".html", ".css", ".js"):
                continue
            text = f.read_text("utf-8")
            if f.name == "ui.css":
                blocks = re.findall(r":root \{.*?\n *\}", text, re.S)
                # both themes define the same colors
                names = [set(re.findall(r"(--[\w-]+): *#", b)) for b in blocks[:2]]
                for b in blocks[:2]:
                    text = text.replace(b, "")
            self.assertEqual(color.findall(text), [], f.name)
        self.assertEqual(names[0], names[1])
        self.assertIn("--accent", names[0])

    def test_counts(self):
        self.call("/api/roots", {"path": str(self.pics)})
        self.assertEqual(json.loads(self.call("/api/counts")[1]), {"all": 1, "untagged": 1, "review": 0, "sure": 0, "check": 0, "check_text": 0, "duplicates": 0})

    def test_folders(self):
        (self.pics / "Вила").mkdir()
        (self.pics / "автобус").mkdir()
        (self.pics / ".скрита").mkdir()
        (self.pics / "бележка.txt").write_text("x")
        got = json.loads(self.call("/api/folders?path=" + urllib.parse.quote(str(self.pics)))[1])
        here = self.pics.resolve()
        self.assertEqual(got, {
            "path": str(here), "name": "pics", "parent": str(here.parent), "photos": 1,
            "folders": [{"name": "автобус", "path": str(here / "автобус")}, {"name": "Вила", "path": str(here / "Вила")}],
        })
        self.assertIsNone(json.loads(self.call("/api/folders?path=/")[1])["parent"])
        self.assertEqual(json.loads(self.call("/api/folders")[1])["path"], str(Path.home().resolve()))
        for bad in (str(self.pics / "няма"), str(self.pics / "a.jpg"), "pics"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.call("/api/folders?path=" + urllib.parse.quote(bad))
            self.assertEqual(e.exception.code, 400)
            e.exception.close()

    def test_folders_refuse_a_foreign_name(self):
        """A site that points its own name at 127.0.0.1 must not see the disk."""
        self.assertEqual(self.raw("/api/folders", host="evil.example")[0], 403)
        for ok in ("localhost:8765", "127.0.0.1", "[::1]:8765"):
            self.assertEqual(self.raw("/api/folders", host=ok)[0], 200, ok)


import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402

if __name__ == "__main__":
    unittest.main()
