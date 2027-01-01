"""Starting the program: which folder opens, the window, a second start, closing."""

import contextlib
import http.client
import io
import json
import os
import random
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

from gallery import __main__ as program
from gallery import db, window
from gallery.server import serve
from gallery.session import Session


def make_img(path: Path, color="red", size=(64, 48)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


def wait_for(what, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(.02)
    raise AssertionError("не се случи навреме")


def ask(url, body=None, **headers):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


class Window:
    """Holds the page open as a browser does."""

    def __init__(self, url):
        host, port = url.split("/")[2].split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=10)
        self.sock.sendall(f"GET /api/window HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        assert b"200" in self.sock.recv(200)

    def close(self):
        self.sock.close()


class Folders(unittest.TestCase):
    """Two folders with photos, a data folder and a home of their own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.data = self.base / "data"
        self.data.mkdir()
        self.db = self.data / "gallery.db"
        self.a, self.b = self.base / "Вила", self.base / "Море"
        make_img(self.a / "a1.jpg")
        make_img(self.a / "Двор" / "a2.jpg", "blue")
        make_img(self.b / "b1.jpg", "green", (70, 50))
        env = mock.patch.dict(os.environ, {"HOME": str(self.base / "home")})
        env.start()
        self.addCleanup(env.stop)

    def conn(self):
        c = db.connect(self.db)
        self.addCleanup(c.close)
        return c

    def know(self, *folders):
        c = self.conn()
        for f in folders:
            db.scan_root(c, db.add_root(c, str(f)))
        return c


class ServerCase(Folders):
    def setUp(self):
        super().setUp()
        self.session = Session(self.db)
        self.httpd = serve(self.db, self.data / "thumbs", "127.0.0.1", 0, self.session)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.session.finder.stop)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def open(self, folder):
        ask(self.url + "/api/open", {"path": str(folder)})
        return wait_for(lambda: (s := ask(self.url + "/api/open"))["state"] != "scanning" and s)

    def names(self):
        return {i["name"] for i in ask(self.url + "/api/images")["items"]}

    def page(self, path="/"):
        with urllib.request.urlopen(self.url + path) as r:
            return r.read().decode()


class SessionTest(ServerCase):
    def test_first_run_has_no_folder_and_shows_the_start_screen(self):
        got = ask(self.url + "/api/start")
        self.assertEqual((got["open"], got["last"], got["default"], got["folders"]), ([], [], [], []))
        self.assertIn("/static/start.js", self.page())

    def test_last_folder_is_the_default(self):
        self.know(self.a, self.b)
        self.assertEqual(self.open(self.b)["state"], "ready")
        self.assertIn("/static/app.js", self.page())
        self.assertIn("/static/start.js", self.page("/start"))
        c = self.conn()
        self.assertEqual(db.last_folders(c), [str(self.b)])
        # a new run of the program
        self.assertEqual(Session(self.db).choices(c)["default"], [str(self.b)])

    def test_old_database_offers_one_of_its_folders(self):
        c = self.know(self.b, self.a)
        self.assertEqual(db.last_folders(c), [])
        got = self.session.choices(c)
        self.assertEqual(got["default"], [str(self.a)])  # the one with most photos
        self.assertEqual({f["path"]: f["count"] for f in got["folders"]}, {str(self.a): 2, str(self.b): 1})

    def test_missing_last_folder_is_marked_and_does_not_open(self):
        c = self.know(self.a, self.b)
        self.open(self.b)
        os.rename(self.b, self.base / "другаде")
        got = Session(self.db).choices(c)
        self.assertEqual((got["last"], got["default"]), ([str(self.b)], [str(self.a)]))
        self.assertEqual({f["path"]: f["exists"] for f in got["folders"]}, {str(self.a): True, str(self.b): False})
        state = self.open(self.b)
        self.assertEqual((state["state"], state["message"]), ("error", f"Папката не съществува: {self.b}"))
        # nothing was forgotten or marked as deleted
        self.assertEqual(len(db.search(c, folder=str(self.b))["items"]), 1)
        self.assertIn(str(self.b), [r["path"] for r in db.roots(c)])

    def test_only_the_open_folder_is_shown_and_tags_survive(self):
        self.open(self.a)
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg"})
        c = self.conn()
        ids = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM images")}
        with c:
            for name, tag in (("a1.jpg", "двор"), ("a2.jpg", "куче")):
                c.execute("INSERT INTO image_tags(image_id, tag_id, source) VALUES (?, ?, 'auto')", (ids[name], db._tag_id(c, tag)))
        db.add_tags(c, [ids["a1.jpg"]], ["бойлер"])
        db.confirm_auto(c, [ids["a1.jpg"]], ["двор"])
        db.remove_tags(c, [ids["a2.jpg"]], ["куче"])

        def kept():
            return ([tuple(r) for r in c.execute("SELECT * FROM image_tags ORDER BY image_id, tag_id")],
                    [tuple(r) for r in c.execute("SELECT * FROM rejected")])

        before = kept()
        self.open(self.b)
        self.assertEqual(self.names(), {"b1.jpg"})
        self.assertEqual(ask(self.url + "/api/tags"), [])
        self.assertEqual(ask(self.url + "/api/counts")["all"], 1)
        self.open(self.a)
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg"})
        self.assertEqual({t["name"] for t in ask(self.url + "/api/tags")}, {"бойлер", "двор"})
        self.assertEqual(kept(), before)
        self.assertEqual(ask(self.url + "/api/auto")["folders"], [str(self.a)])

    def test_errors_keep_the_old_folder_and_forget_the_new_one(self):
        self.open(self.a)
        empty = self.base / "празна"
        empty.mkdir()
        broken = self.base / "счупени"
        broken.mkdir()
        (broken / "x.jpg").write_bytes(b"not an image")
        for folder, words in ((empty, "няма снимки"), (broken, "не могат да се прочетат"), (self.base / "няма", "не съществува")):
            state = self.open(folder)
            self.assertEqual(state["state"], "error", folder)
            self.assertIn(words, state["message"])
            self.assertEqual(self.names(), {"a1.jpg", "a2.jpg"})
        self.assertEqual([f["path"] for f in ask(self.url + "/api/start")["folders"]], [str(self.a)])
        ask(self.url + "/api/open/cancel", {})
        self.assertEqual(ask(self.url + "/api/open"), {"state": "idle"})

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_no_access(self):
        c = self.know(self.a)
        self.a.chmod(0)
        self.addCleanup(self.a.chmod, 0o755)
        state = self.open(self.a)
        self.assertEqual((state["state"], state["message"]), ("error", f"Няма достъп до папката: {self.a}"))
        self.assertEqual(db.view_counts(c, str(self.a))["all"], 2)

    def test_an_empty_mount_point_does_not_delete_the_photos(self):
        c = self.know(self.a)
        for f in list(self.a.rglob("*.jpg")):
            f.unlink()
        self.assertEqual(self.open(self.a)["state"], "error")
        self.assertEqual(db.view_counts(c, str(self.a))["all"], 2)

    def test_progress_and_cancel(self):
        many = self.base / "Много"
        for i in range(120):
            make_img(many / f"{i}.png", size=(4, 4))
        seen, gate, real = threading.Event(), threading.Event(), db._read_meta

        def slow(path):
            if path.endswith("99.png"):  # late in the list
                seen.set()
                gate.wait(10)
            return real(path)

        with mock.patch.object(db, "_read_meta", slow):
            ask(self.url + "/api/open", {"path": str(many)})
            self.assertTrue(seen.wait(10))
            state = ask(self.url + "/api/open")
            self.assertEqual((state["state"], state["name"], state["total"]), ("scanning", "Много", 120))
            self.assertGreaterEqual(state["done"], 100)
            self.assertTrue(self.session.busy)
            threading.Timer(.2, gate.set).start()
            ask(self.url + "/api/open/cancel", {})
        self.assertEqual(ask(self.url + "/api/open"), {"state": "idle"})
        self.assertEqual(ask(self.url + "/api/start")["folders"], [])
        self.assertEqual(self.open(many)["state"], "ready")
        self.assertEqual(ask(self.url + "/api/counts")["all"], 120)

    def test_no_scan_opens_a_known_folder_as_it_is(self):
        self.know(self.a)
        make_img(self.a / "нова.jpg", "white")
        self.session.rescan = False
        self.open(self.a)
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg"})
        self.assertEqual(self.open(self.b)["state"], "ready")  # a new one is always scanned
        self.assertEqual(self.names(), {"b1.jpg"})

    def test_other_pages_are_refused(self):
        self.open(self.a)
        host = self.url[len("http://"):]
        stopped = []
        self.session.stop = lambda: stopped.append(1)

        def status(method, path, headers):
            c = http.client.HTTPConnection(host, timeout=10)
            c.request(method, path, body=json.dumps({"path": str(self.b)}) if method == "POST" else None,
                      headers={"Content-Type": "application/json", **headers})
            code = c.getresponse().status
            c.close()
            return code

        foreign = ({"Origin": "http://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"},
                   {"Host": "evil.example", "Origin": "http://evil.example"}, {"Host": "evil.example"},
                   {"Sec-Fetch-Site": "cross-site"})
        posts = ("/api/open", "/api/open/cancel", "/api/quit", "/api/roots", "/api/roots/remove", "/api/scan", "/api/tags/add")
        gets = ("/api/folders", "/api/start", "/api/open", "/api/running", "/api/window")
        for headers in foreign:
            for method, paths in (("POST", posts), ("GET", gets)):
                for path in paths:
                    self.assertEqual(status(method, path, headers), 403, (path, headers))
        self.assertEqual((self.session.folders, stopped), ([str(self.a)], []))
        own = {"Origin": self.url, "Sec-Fetch-Site": "same-origin"}
        self.assertEqual(status("GET", "/api/start", own), 200)
        self.assertEqual(status("POST", "/api/open", own), 200)
        self.assertEqual(status("POST", "/api/quit", own), 200)
        wait_for(lambda: stopped)

    def test_removing_the_open_folder_closes_it(self):
        self.open(self.a)
        ask(self.url + "/api/roots/remove", {"path": str(self.a)})
        got = ask(self.url + "/api/start")
        self.assertEqual((got["open"], got["last"], got["folders"]), ([], [], []))
        self.assertIn("/static/start.js", self.page())

    def test_open_wants_a_full_path(self):
        for bad in ({}, {"path": "Вила"}, {"path": 5}, {"paths": []}, {"paths": str(self.a)}, {"paths": [str(self.a), "Вила"]}, {"paths": [None]}):
            with self.assertRaises(urllib.error.HTTPError) as e:
                ask(self.url + "/api/open", bad)
            self.assertEqual(e.exception.code, 400)
            e.exception.close()


class SeveralFoldersTest(ServerCase):
    """Folders that are open together, and one that is not among them."""

    def setUp(self):
        super().setUp()
        self.c = self.base / "Планина"
        make_img(self.c / "c1.jpg", "black", (90, 30))

    def open(self, *folders):
        ask(self.url + "/api/open", {"paths": [str(f) for f in folders]})
        return wait_for(lambda: (s := ask(self.url + "/api/open"))["state"] != "scanning" and s)

    def get(self, path):
        return ask(self.url + path)

    def tag(self, name, *tags):
        c = self.conn()
        db.add_tags(c, [c.execute("SELECT id FROM images WHERE name = ?", (name,)).fetchone()[0]], list(tags))

    def test_photos_counts_tags_and_search_are_from_both(self):
        self.know(self.a, self.b, self.c)
        self.tag("a1.jpg", "лято")
        self.tag("b1.jpg", "лято", "плаж")
        self.tag("c1.jpg", "лято", "сняг")
        self.assertEqual(self.open(self.b, self.a)["state"], "ready")
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg", "b1.jpg"})
        self.assertEqual({t["name"]: t["count"] for t in self.get("/api/tags")}, {"лято": 2, "плаж": 1})
        counts = self.get("/api/counts")
        self.assertEqual((counts["all"], counts["untagged"], self.get("/api/kinds")["all"]), (3, 1, 3))
        for q, found in (("лято", {"a1.jpg", "b1.jpg"}), ("сняг", set()), ("папка:планина", set()), ("море", {"b1.jpg"})):
            self.assertEqual({i["name"] for i in self.get("/api/images?q=" + urllib.parse.quote(q))["items"]}, found, q)
        self.assertEqual(self.get("/api/auto")["folders"], sorted([str(self.a), str(self.b)]))

    def test_similar_photos_are_from_both(self):
        import numpy as np

        from gallery import ai

        c = self.know(self.a, self.b, self.c)
        ids = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM images")}
        with c:
            c.executemany("INSERT INTO embeddings(image_id, model, mtime, vec) VALUES (?, 'm', 0, ?)",
                          [(i, ai.to_blob(np.array([1, k], np.float32))) for k, i in enumerate(ids.values())])
        self.open(self.a, self.b)
        self.assertEqual({i["name"] for i in self.get(f"/api/images?like={ids['a1.jpg']}")["items"]}, {"a2.jpg", "b1.jpg"})

    def test_a_scan_again_looks_in_both(self):
        self.open(self.a, self.b)
        make_img(self.a / "нова1.jpg", "white")
        make_img(self.b / "нова2.jpg", "gray", (31, 30))
        self.know(self.c)
        make_img(self.c / "нова3.jpg", "gray", (32, 30))
        stats = ask(self.url + "/api/scan", {})["stats"]
        self.assertEqual((stats["added"], stats["seen"], stats["away"]), (2, 5, []))
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg", "b1.jpg", "нова1.jpg", "нова2.jpg"})

    def test_a_folder_in_another_one_is_counted_once(self):
        inner, hidden = self.a / "Двор", self.a / ".скрита"
        make_img(hidden / "h.jpg", "pink")
        for folders in ((inner, self.a), (self.a, inner, self.b), (hidden, self.a)):
            seen, real = [], db.scan_root
            with mock.patch.object(db, "scan_root", lambda conn, root, *a, **k: seen.append(root) or real(conn, root, *a, **k)):
                state = self.open(*folders)
            self.assertEqual(state["state"], "ready")
            self.assertEqual(seen, [str(f) for f in sorted(folders) if f != inner])
            names = [i["name"] for i in self.get("/api/images")["items"]]
            want = ["a1.jpg", "a2.jpg", *(["b1.jpg"] if self.b in folders else []), *(["h.jpg"] if hidden in folders else [])]
            self.assertEqual((sorted(names), self.get("/api/counts")["all"], state["total"], state["done"] <= state["total"]),
                             (want, len(want), len(want), True))
            # a hidden folder is not a part of the one around it, so the scan of that one does not hide its photos
            self.assertEqual(ask(self.url + "/api/scan", {})["stats"]["missing"], 0)
            self.assertEqual(self.get("/api/counts")["all"], len(want))

    def show(self, *folders):
        try:
            ask(self.url + "/api/show", {"paths": [str(f) for f in folders]})
        except urllib.error.HTTPError as e:
            with e:
                return json.loads(e.read())["error"]
        self.session._thread.join(10)
        return ""

    def test_folders_are_ticked_without_opening_them_again(self):
        self.know(self.a, self.b)
        self.open(self.a)
        make_img(self.b / "нова.jpg", "gray", (31, 30))
        self.assertEqual(self.show(self.a, self.b), "")
        got = self.get("/api/start")
        self.assertEqual((got["open"], got["last"]), (sorted([str(self.a), str(self.b)]),) * 2)
        self.assertEqual(self.names(), {"a1.jpg", "a2.jpg", "b1.jpg", "нова.jpg"})  # the new file was found in the background
        self.assertEqual(self.get("/api/auto")["checked"], {"n": 1, "message": ""})
        self.assertEqual(self.show(self.b), "")
        self.assertEqual((self.names(), self.get("/api/start")["last"]), ({"b1.jpg", "нова.jpg"}, [str(self.b)]))
        self.assertEqual(self.get("/api/auto")["checked"]["n"], 1)  # nothing new

    def test_what_cannot_be_ticked(self):
        self.know(self.a, self.b)
        self.open(self.a)
        os.rename(self.b, self.base / "изключен диск")
        self.assertIn("не съществува", self.show(self.a, self.b))
        self.assertIn("не е в списъка", self.show(self.c))
        self.assertIn("Изберете папка", self.show())
        self.assertEqual(self.get("/api/start")["open"], [str(self.a)])
        self.b.mkdir()  # an empty mount point: the photos stay, and the page is told
        self.assertEqual(self.show(self.b), "")
        self.assertIn("няма снимки", self.get("/api/auto")["checked"]["message"])
        self.assertEqual(self.names(), {"b1.jpg"})

    def test_a_closed_folder_says_how_many_photos_wait(self):
        from gallery import ocr

        c = self.know(self.a, self.b)
        self.open(self.b)
        self.session.tagger = mock.Mock(ok=True, model_name="m", busy=False)
        with mock.patch.object(ocr, "chosen", return_value=""):
            waiting = lambda: {Path(f["path"]).name: f["waiting"] for f in self.session.choices(c)["folders"]}
            self.assertEqual(waiting(), {"Вила": 2, "Море": 0})
            with c:
                c.execute("INSERT INTO embeddings(image_id, model, mtime, vec) SELECT id, 'm', mtime, x'' FROM images WHERE name = 'a1.jpg'")
            self.assertEqual(waiting()["Вила"], 1)
            db.set_settings(c, {"auto_enabled": "0"})
            self.assertEqual(waiting()["Вила"], 0)

    def test_a_missing_folder_does_not_stop_the_others(self):
        self.open(self.a, self.b)
        self.tag("b1.jpg", "плаж")
        c, away = self.conn(), self.base / "изключен диск"
        os.rename(self.b, away)
        for folder, words in ((self.b, "не съществува"), (self.b, "няма снимки")):  # an empty mount point is the same
            self.assertEqual(self.open(self.a, folder)["state"], "ready", words)
            got = self.get("/api/start")
            self.assertEqual((got["open"], got["last"], got["default"]), ([str(self.a)], [str(self.a), str(self.b)], [str(self.a), str(self.b)]))
            self.assertEqual([a["path"] for a in got["absent"]], [str(self.b)])
            self.assertIn(words, got["absent"][0]["message"])
            self.assertEqual(self.names(), {"a1.jpg", "a2.jpg"})
            self.assertEqual(ask(self.url + "/api/scan", {})["stats"]["missing"], 0)
            self.assertEqual([(i["name"], i["tags"]) for i in db.search(c, folder=str(self.b))["items"]], [("b1.jpg", ["плаж"])])
            self.b.mkdir(exist_ok=True)
        self.b.rmdir()
        os.rename(away, self.b)
        self.open(*self.get("/api/start")["last"])
        self.assertEqual((self.names(), self.get("/api/start")["absent"]), ({"a1.jpg", "a2.jpg", "b1.jpg"}, []))

    def test_a_missing_folder_inside_an_open_one_keeps_its_photos(self):
        inner = self.a / "Двор"
        self.open(self.a, inner)
        os.rename(inner, self.base / "другаде")
        self.assertEqual(self.open(self.a, inner)["state"], "ready")
        ask(self.url + "/api/scan", {})
        self.assertEqual(db.view_counts(self.conn(), str(inner))["all"], 1)

    def test_one_that_goes_missing_later_does_not_stop_the_scan(self):
        self.open(self.a, self.b)
        os.rename(self.b, self.base / "другаде")
        make_img(self.a / "нова.jpg", "white")
        stats = ask(self.url + "/api/scan", {})["stats"]
        self.assertEqual((stats["added"], stats["missing"], stats["away"]), (1, 0, [f"Папката не съществува: {self.b}"]))
        self.b.mkdir()  # the place where the disk was
        self.assertEqual(ask(self.url + "/api/scan", {})["stats"]["missing"], 0)
        self.assertEqual(db.view_counts(self.conn(), str(self.b))["all"], 1)
        self.b.rmdir()
        os.rename(self.a, self.base / "и тя")
        with self.assertRaises(urllib.error.HTTPError) as e:
            ask(self.url + "/api/scan", {})
        self.assertIn("не съществува", json.loads(e.exception.read())["error"])
        e.exception.close()

    def test_none_can_be_opened(self):
        self.open(self.a)
        empty = self.base / "празна"
        empty.mkdir()
        state = self.open(empty, self.base / "няма")
        self.assertEqual((state["state"], state["message"]),
                         ("error", f"В тази папка няма снимки: {empty}\nПапката не съществува: {self.base / 'няма'}"))
        got = self.get("/api/start")
        self.assertEqual((got["open"], got["last"], [f["path"] for f in got["folders"]]), ([str(self.a)], [str(self.a)], [str(self.a)]))
        # a new one that does not open next to a good one is told about, but not remembered
        self.assertEqual(self.open(self.b, empty)["state"], "ready")
        got = self.get("/api/start")
        self.assertEqual((got["open"], got["last"], [a["path"] for a in got["absent"]]), ([str(self.b)], [str(self.b)], [str(empty)]))
        self.assertNotIn(str(empty), [f["path"] for f in got["folders"]])

    def test_the_choice_is_remembered(self):
        self.know(self.c)
        self.open(self.b, self.a)
        got = Session(self.db).choices(self.conn())  # a new run of the program
        self.assertEqual((got["open"], got["last"], got["default"]), ([], *[sorted([str(self.a), str(self.b)])] * 2))

    def test_removing_one_of_the_open_folders(self):
        self.open(self.a, self.b, self.a / "Двор")
        ask(self.url + "/api/roots/remove", {"path": str(self.a)})
        got = self.get("/api/start")
        self.assertEqual(got["open"], got["last"])
        self.assertEqual((got["open"], self.names()), (sorted([str(self.a / "Двор"), str(self.b)]), {"a2.jpg", "b1.jpg"}))
        self.assertIn("/static/app.js", self.page())
        ask(self.url + "/api/roots/remove", {"path": str(self.a / "Двор")})
        ask(self.url + "/api/roots/remove", {"path": str(self.b)})
        self.assertEqual(self.get("/api/start")["open"], [])
        self.assertIn("/static/start.js", self.page())

    def test_cancel_forgets_all_new_folders(self):
        self.know(self.a)
        real, gate, seen = db._read_meta, threading.Event(), threading.Event()

        def slow(path):
            if path.endswith("c1.jpg"):
                seen.set()
                gate.wait(10)
            return real(path)

        with mock.patch.object(db, "_read_meta", slow):
            ask(self.url + "/api/open", {"paths": [str(self.a), str(self.b), str(self.c)]})
            self.assertTrue(seen.wait(10))
            self.assertEqual(self.get("/api/open")["name"], "3 папки")
            threading.Timer(.2, gate.set).start()
            ask(self.url + "/api/open/cancel", {})
        got = self.get("/api/start")
        self.assertEqual((got["open"], [f["path"] for f in got["folders"]]), ([], [str(self.a)]))


class FolderDataTest(Folders):
    """What opening one folder may do to the others."""

    def test_nothing_chosen_is_not_everything(self):
        c = self.know(self.a, self.b)
        self.assertEqual((db.view_counts(c, [])["all"], db.view_counts(c, "")["all"]), (0, 3))
        self.assertEqual((db.search(c, folder=[])["total"], db.tag_counts(c, [])), (0, []))

    def test_names_that_look_alike(self):
        upper, lower, longer = self.base / "Pics", self.base / "pics", self.base / "Pics_2"
        for f in (upper, lower, longer):
            make_img(f / f"{f.name}.jpg", size=(10 + len(f.name), 9 + (f is lower)))
        c = self.know(upper, lower, longer)
        for f in (upper, lower, longer):
            db.scan_root(c, str(f))
            self.assertEqual([i["name"] for i in db.search(c, folder=str(f))["items"]], [f"{f.name}.jpg"])

    def test_a_copy_does_not_take_the_tags_of_an_unplugged_disk(self):
        c = self.know(self.a)
        old = c.execute("SELECT id FROM images WHERE name = 'a1.jpg'").fetchone()[0]
        db.add_tags(c, [old], ["вила"])
        away = self.base / "away"
        copy = self.base / "Копие"
        make_img(copy / "a1.jpg")
        os.rename(self.a, away)
        db.scan_root(c, db.add_root(c, str(copy)))
        tags = {t["name"]: t["count"] for t in db.tag_counts(c, str(copy))}
        self.assertEqual(tags, {"вила": 1})
        os.rename(away, self.a)
        db.scan_root(c, str(self.a))
        self.assertEqual(db.tags_for(c, [old])[old]["tags"], ["вила"])
        self.assertEqual(db.get_image(c, old)["path"], str(self.a / "a1.jpg"))

    def test_removing_a_subfolder_keeps_the_photos_of_the_bigger_one(self):
        inner = self.a / "Двор"
        c = self.know(self.a, inner)
        db.remove_root(c, str(inner))
        self.assertEqual(db.view_counts(c, str(self.a))["all"], 2)
        db.add_root(c, str(inner))
        db.remove_root(c, str(self.a))
        self.assertEqual([i["name"] for i in db.search(c)["items"]], ["a2.jpg"])


class TaggerTest(Folders):
    def test_new_photos_only_in_the_open_folder(self):
        from gallery import autotag, ocr

        c = self.know(self.a, self.b)
        self.assertEqual(len(autotag.pending(c, "m")), 3)  # --tag-only works on all of them
        self.assertEqual(len(autotag.pending(c, "m", str(self.b))), 1)
        settings = {**db.get_settings(c), "ocr_enabled": "1", "ocr_scope": "all"}
        self.assertEqual(ocr.count_pending(c, settings, str(self.a)), 2)
        self.assertEqual(len(ocr.pending(c, settings, folder=str(self.b))), 1)

    def test_new_photos_in_every_open_folder_and_no_other(self):
        """The whole way: folders are opened, and a small model and reader note what they were given."""
        import numpy as np
        from gallery import autotag, ocr

        other = self.base / "Планина"
        make_img(other / "c1.jpg", "black")
        c = self.know(self.a, self.b, other)
        db.set_settings(c, {"ocr_enabled": "1", "ocr_scope": "all"})
        looked, read = [], []

        class Model:
            name, scale = "m", 1.0
            load_image = staticmethod(lambda path: looked.append(Path(path).name) or Image.new("RGB", (4, 4)))
            embed_images = staticmethod(lambda images: np.tile(np.array([1, 0], np.float32), (len(images), 1)))
            embed_texts = staticmethod(lambda texts: np.tile(np.array([0, 1], np.float32), (len(texts), 1)))
            probs = staticmethod(lambda X, T: np.zeros((len(X), len(T))))

        with (mock.patch("gallery.ai.get_model", return_value=Model()), mock.patch("gallery.ai.available", return_value=(True, "")),
              mock.patch.object(ocr, "available", return_value=(True, "")),
              mock.patch.object(ocr, "read_text", lambda path, rotation: read.append(Path(path).name) or "текст")):
            tagger = autotag.AutoTagger(self.db, self.base).start()
            self.addCleanup(tagger.stop)
            session = Session(self.db, tagger)
            tagger.request()  # nothing is open yet
            wait_for(lambda: not tagger.busy)
            self.assertEqual((looked, read), ([], []))
            session.open([str(self.a), str(self.b)])
            wait_for(lambda: session.opening["state"] == "ready" and not tagger.busy)
        self.assertEqual((sorted(looked), sorted(read)), (["a1.jpg", "a2.jpg", "b1.jpg"],) * 2)
        self.assertEqual(ocr.count_pending(c, db.get_settings(c), str(other)), 1)

    def test_another_folder_interrupts_and_work_counts_as_busy(self):
        from gallery import autotag

        self.know(self.a, self.b)
        started, seen = threading.Event(), []

        def slow(conn, model, progress, stop, folder, give_way):
            seen.append(folder)
            if folder == [str(self.a)]:
                started.set()
                self.assertTrue(stop.wait(10))
            return 0

        with (mock.patch("gallery.ai.get_model", return_value=mock.Mock()), mock.patch("gallery.ai.available", return_value=(True, "")),
              mock.patch.object(autotag, "embed_pending", slow), mock.patch.object(autotag, "retag", return_value={"auto": 0, "text": 0, "file": 0}),
              mock.patch.object(autotag, "pending", return_value=["a photo"]), mock.patch("gallery.kinds.classify")):
            tagger = autotag.AutoTagger(self.db, self.base)
            self.assertFalse(tagger.busy)
            tagger.start()
            self.addCleanup(tagger.stop)
            tagger.open_folders([str(self.a)])
            self.assertTrue(started.wait(10))
            self.assertTrue(tagger.busy)
            tagger.open_folders([str(self.b)])
            wait_for(lambda: not tagger.busy)
        self.assertEqual(seen, [[str(self.a)], [str(self.b)]])


class ProgramTest(Folders):
    """main() with a browser that only notes what it was asked to open."""

    def setUp(self):
        super().setUp()
        self.windows, self.errors = [], []
        for name, value in (("open_window", lambda url, profile: self.windows.append(url) or True),
                            ("has_display", lambda: True), ("show_error", self.errors.append), ("notify", lambda text: None)):
            p = mock.patch.object(window, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("grace", 1), ("handover", 2), ("first", 60)):
            p = mock.patch.object(Session, name, value)
            p.start()
            self.addCleanup(p.stop)
        # below the ports that the system gives to outgoing connections, so nobody takes it meanwhile
        self.port = random.randrange(20000, 32000)
        self.out = io.StringIO()

    def main(self, *args):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            return program.main(["--data", str(self.data), "--port", str(self.port), "--no-auto", *map(str, args)])

    def start(self, *args):
        """Run the program in the background. Returns its address and a function that waits for its end."""
        code = []
        t = threading.Thread(target=lambda: code.append(self.main(*args)), daemon=True)
        t.start()
        file = self.data / "gallery.url"
        url = wait_for(lambda: file.is_file() and file.read_text())

        def stop():
            with contextlib.suppress(OSError):
                ask(url + "api/quit", {})
            t.join(10)
            self.assertFalse(t.is_alive())

        self.addCleanup(stop)
        return url, lambda: (t.join(10), code)[1]

    def test_start_screen_comes_before_any_scan(self):
        self.know(self.a)
        with mock.patch.object(db, "scan_root", side_effect=AssertionError("сканиране преди избора")):
            url, _ = self.start()
            wait_for(lambda: self.windows)
            self.assertEqual(self.windows, [url])
            self.assertEqual(ask(url + "api/open"), {"state": "idle"})
            self.assertEqual(ask(url + "api/start")["open"], [])

    def test_a_folder_argument_skips_the_start_screen(self):
        url, _ = self.start(self.a, self.b)
        wait_for(lambda: self.windows)
        self.assertEqual(self.windows, [url + "start#opening"])
        wait_for(lambda: ask(url + "api/start")["open"] == [str(self.a)])
        self.assertEqual([f["path"] for f in ask(url + "api/start")["folders"]], [str(self.a), str(self.b)])

    def test_a_bad_folder_argument_is_shown_in_the_window(self):
        url, _ = self.start(self.base / "няма")
        self.assertEqual(wait_for(lambda: (s := ask(url + "api/open"))["state"] == "error" and s)["message"],
                         f"Папката не съществува: {self.base / 'няма'}")

    def test_second_start_opens_the_running_copy(self):
        url, _ = self.start()
        wait_for(lambda: self.windows)
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.windows, [url, url])
        self.assertEqual(self.main(self.b), 0)
        self.assertEqual(self.windows[2:], [url + "start#opening"])
        wait_for(lambda: ask(url + "api/start")["open"] == [str(self.b)])
        # also when the first copy has not written its address yet
        (self.data / "gallery.url").unlink()
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.windows[3:], [url])
        self.assertEqual(self.errors, [])

    def test_other_data_or_another_program_on_the_port(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", self.port))
            busy.listen()
            with mock.patch.object(program, "_ask", side_effect=TimeoutError):
                url, _ = self.start()
        self.assertNotIn(f":{self.port}/", url)
        self.assertFalse(program._is_this_gallery(url, self.base / "other"))
        self.assertTrue(program._is_this_gallery(url, self.data))

    def test_a_stale_address_does_not_stop_the_start(self):
        (self.data / "gallery.url").write_text("http://127.0.0.1:1/")
        code = []
        t = threading.Thread(target=lambda: code.append(self.main()), daemon=True)
        t.start()
        url = f"http://127.0.0.1:{self.port}/"
        wait_for(lambda: program._is_this_gallery(url, self.data))
        ask(url + "api/quit", {})
        t.join(10)
        self.assertEqual(code, [0])

    def test_quit_from_the_window(self):
        url, end = self.start()
        w = Window(url)
        ask(url + "api/quit", {})
        self.assertEqual(end(), [0])
        w.close()
        self.assertFalse((self.data / "gallery.url").exists())

    def test_stops_after_the_window_closes_but_not_on_reload(self):
        url, end = self.start()
        w = Window(url)
        time.sleep(1.5)
        w.close()
        w = Window(url)  # a reload
        time.sleep(1.5)
        self.assertEqual(ask(url + "api/open"), {"state": "idle"})
        w.close()
        self.assertEqual(end(), [0])

    def test_work_is_finished_before_stopping(self):
        busy, told = mock.PropertyMock(return_value=True), []
        with mock.patch.object(Session, "busy", busy), mock.patch.object(window, "notify", told.append):
            url, end = self.start()
            Window(url).close()
            wait_for(lambda: told)
            time.sleep(1.5)
            self.assertEqual(ask(url + "api/open"), {"state": "idle"})
            busy.return_value = False
            self.assertEqual(end(), [0])
            self.assertEqual(len(told), 1)

    def test_no_browser_keeps_running(self):
        url, _ = self.start("--no-browser")
        Window(url).close()
        time.sleep(1.5)
        self.assertEqual(ask(url + "api/open"), {"state": "idle"})
        self.assertEqual(self.windows, [])

    def test_no_window_at_all(self):
        # the browser says that it started, but no page ever comes
        with mock.patch.object(Session, "first", .5):
            self.assertEqual(self.main(), 0)  # ends by itself
        self.assertEqual(len(self.errors), 1)
        with mock.patch.object(window, "open_window", lambda url, profile: False):
            self.assertEqual(self.main(), 0)
        self.assertEqual(len(self.errors), 2)
        self.assertIn("Нужен е браузър", self.errors[0])
        self.assertIn("Нужен е браузър", window.log_path().read_text("utf-8"))

    def test_no_display_only_tells_the_address(self):
        with mock.patch.object(window, "open_window", lambda url, profile: False), mock.patch.object(window, "has_display", lambda: False):
            url, _ = self.start()
            wait_for(lambda: f"Отворете {url} в браузър" in self.out.getvalue())
            self.assertEqual(ask(url + "api/open"), {"state": "idle"})

    def test_failed_start_is_shown_and_logged(self):
        self.db.write_bytes(b"this is not a database, but it is long enough to be read as one" * 20)
        self.assertEqual(self.main(), 1)
        self.assertIn("не можа да се стартира", self.errors[0])
        self.assertIn(str(window.log_path()), self.errors[0])
        self.assertIn("Traceback", window.log_path().read_text("utf-8"))
        self.assertTrue(str(window.log_path()).startswith(str(self.base)))

    def test_tag_only_never_asks(self):
        with (mock.patch("gallery.ai.get_model", return_value=mock.Mock()) as model, mock.patch("gallery.autotag.embed_pending", return_value=0),
              mock.patch("gallery.autotag.retag", return_value={"auto": 0, "folder": 0, "text": 0, "file": 0}), mock.patch("gallery.kinds.classify"),
              mock.patch.object(program, "_run") as run):
            self.assertEqual(self.main("--tag-only", self.a), 0)
        model.assert_called_once()
        run.assert_not_called()
        self.assertEqual(self.windows, [])
        self.assertIn("нови 2", self.out.getvalue())


class BrowserTest(unittest.TestCase):
    """open_window() with browsers that are small scripts."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"PATH": str(self.dir), "HOME": str(self.dir), "DISPLAY": ":99"})
        env.start()
        self.addCleanup(env.stop)

    def browser(self, name, code=0):
        f = self.dir / name
        f.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{self.dir}/{name}.args"\nexit {code}\n')
        f.chmod(f.stat().st_mode | stat.S_IXUSR)

    def args(self, name):
        f = self.dir / f"{name}.args"
        return f.read_text().splitlines() if f.exists() else None

    def test_own_window_with_the_name_of_the_program(self):
        self.browser("google-chrome")
        self.assertTrue(window.open_window("http://127.0.0.1:1/", self.dir / "p"))
        self.assertIn("--app=http://127.0.0.1:1/", self.args("google-chrome"))
        self.assertIn(f"--class={window.APP_ID}", self.args("google-chrome"))
        self.assertIn(f"--user-data-dir={self.dir / 'p' / 'google-chrome'}", self.args("google-chrome"))

    def test_a_broken_browser_is_skipped(self):
        self.browser("brave-browser", code=1)
        self.browser("google-chrome")
        self.assertTrue(window.open_window("http://127.0.0.1:1/", self.dir / "p"))
        self.assertIsNotNone(self.args("google-chrome"))

    def test_without_chromium_a_normal_tab(self):
        with mock.patch("webbrowser.open", return_value=True) as tab:
            self.assertTrue(window.open_window("http://127.0.0.1:1/", self.dir / "p"))
        tab.assert_called_once_with("http://127.0.0.1:1/")

    def test_without_any_browser_or_display(self):
        with mock.patch("webbrowser.open", return_value=False):
            self.assertFalse(window.open_window("http://127.0.0.1:1/", self.dir / "p"))
        self.browser("google-chrome")
        with mock.patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), mock.patch("webbrowser.open") as tab:
            if window.has_display():
                self.skipTest("only Linux works without a display")
            self.assertFalse(window.open_window("http://127.0.0.1:1/", self.dir / "p"))
            tab.assert_not_called()
        self.assertIsNone(self.args("google-chrome"))


if __name__ == "__main__":
    unittest.main()
