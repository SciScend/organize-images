"""Local HTTP server: JSON API, thumbnails and the single-page UI."""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import select
import shutil
import threading
import traceback
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageOps

from . import __version__, autotag, backup, db, kinds, meaning, ocr, ranker, verify, words
from .lang import chosen, page, render, said, tr, write_file
from .models import NAMES, SEARCH
from .session import Session

STATIC = Path(__file__).parent / "static"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
THUMB_SIZE = 480
FULL_SIZE = 3200  # a turned photo in the viewer; enough to read a document
MAX_BODY = 20_000_000
NOT_IN_BROWSERS = {".tif", ".tiff"}                   # shown as a JPEG copy
MAY_BE_CLEAR = {".png", ".gif", ".webp", ".tif", ".tiff"}  # formats with transparency


class Problem(Exception):
    """A request that cannot be done, with the reason in words for the user."""

    def __init__(self, text: str, status=HTTPStatus.BAD_REQUEST):
        super().__init__(text)
        self.status = status


def make_thumb(src: str, dest: Path, mtime: float, rotation: int = 0, size: int = THUMB_SIZE) -> bool:
    if dest.exists() and dest.stat().st_mtime >= mtime:
        return True
    try:
        with Image.open(src) as im:
            im.draft("RGB", (size * 2, size * 2))  # fast JPEG downscale
            im = db.turn(ImageOps.exif_transpose(im), rotation)
            im.thumbnail((size, size))
            if im.has_transparency_data:
                im = im.convert("RGBA")
                paper = Image.new("RGB", im.size, "white")
                paper.paste(im, mask=im.getchannel("A"))
                im = paper
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(f".{threading.get_ident()}.tmp")
            im.save(tmp, "JPEG", quality=82 if size == THUMB_SIZE else 92)
            os.replace(tmp, dest)
        return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def static_file(name: str) -> Path | None:
    """A file directly inside static/, or None. The name is only compared with the
    names that are there, so no request can lead out of the folder."""
    for f in STATIC.iterdir():
        if f.name == name and f.suffix in STATIC_TYPES and f.is_file() and not f.is_symlink():
            return f
    return None


def list_folder(raw: str) -> dict:
    """The subfolders of a folder, for choosing one in the page. "" is the home folder."""
    path = Path(raw).expanduser() if raw else Path.home()
    if not path.is_absolute():
        raise ValueError(tr("Напишете целия път, например /home/ime/Pictures"))
    path = path.resolve()
    if not path.is_dir():
        raise ValueError(tr("Папката не съществува: {path}", path=path))
    folders, photos = [], 0
    try:
        with os.scandir(path) as entries:
            for e in entries:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir():
                        folders.append({"name": e.name, "path": str(path / e.name)})
                    elif os.path.splitext(e.name)[1].lower() in db.IMAGE_EXTS:
                        photos += 1
                except OSError:
                    continue
    except OSError:
        raise ValueError(tr("Папката не може да се отвори: {path}", path=path)) from None
    folders.sort(key=lambda f: f["name"].lower())
    return {"path": str(path), "name": path.name or str(path),
            "parent": str(path.parent) if path.parent != path else None,
            "folders": folders, "photos": photos}


def make_handler(db_path: Path, thumbs: Path, session: Session):
    tagger = session.tagger

    def kick(full: bool, delay: float = 0.0):
        if tagger is not None:
            tagger.request(full=full, delay=delay)

    class Handler(BaseHTTPRequestHandler):
        server_version = "Gallery"
        sys_version = ""

        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        # ------------------------------------------------ helpers
        def end_headers(self):
            # the page uses only its own files, and no other page can show it inside itself
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; "
                                                        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def _guard(self, answer):
            """Every request gets an answer, and the details of a mistake go to the log."""
            try:
                answer()
            except Problem as e:
                self._error(said(e), e.status)
            except OSError as e:
                if isinstance(e, ConnectionError):
                    return  # the page did not wait for the answer
                session.log(traceback.format_exc())
                self._error(tr("Файл или папка не може да се ползва: {why}", why=e.strerror or e), HTTPStatus.INTERNAL_SERVER_ERROR)
            except Exception:
                session.log(traceback.format_exc())
                self._error(tr("Нещо се обърка в програмата. Подробностите са в дневника."), HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_GET(self):
            self._guard(self._get)

        def do_POST(self):
            self._guard(self._post)

        @staticmethod
        def _number(raw, name: str = tr("номер"), low: int = 0) -> int:
            try:
                n = int(raw)
            except (ValueError, TypeError, OverflowError):
                raise Problem(tr("Невалиден {what}", what=name)) from None
            if not low <= n < 2**63:
                raise Problem(tr("Невалиден {what}", what=name))
            return n

        def _ids(self, conn, body: dict, key: str = "ids") -> list[int]:
            raw = body.get(key)
            if not isinstance(raw, list) or not raw:
                raise Problem(tr("Изберете снимки"))
            ids = list(dict.fromkeys(self._number(i, tr("номер на снимка")) for i in raw))
            known = conn.execute("SELECT COUNT(*) FROM images WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchone()[0]
            if known < len(ids):
                raise Problem(tr("Няма такава снимка"), HTTPStatus.NOT_FOUND)
            return ids

        @staticmethod
        def _words(body: dict, key: str) -> str:
            text = body.get(key, "")
            if not isinstance(text, str):
                raise Problem(tr("Невалидни данни"))
            return text

        @staticmethod
        def _tag_list(body: dict) -> list[str]:
            tags = body.get("tags") or []
            if isinstance(tags, str):
                tags = db.split_tags(tags)
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise Problem(tr("Невалидни данни"))
            return list(dict.fromkeys(t for t in map(db.normalize_tag, tags) if t))

        def _tag_names(self, body: dict) -> list[str]:
            """Tags that exist, by the names they have, for an action on whole tags."""
            names = body.get("tags") if "tags" in body else [self._words(body, "tag")]
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise Problem(tr("Невалидни данни"))
            names = list(dict.fromkeys(n for n in (" ".join(n.split()).lower() for n in names) if n))
            if not names:
                raise Problem(tr("Изберете таг"))
            return names

        def _conn(self):
            return db.connect(db_path)

        def _json(self, data, status=HTTPStatus.OK):
            body = json.dumps(render(data, chosen(db_path)), ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _error(self, msg, status=HTTPStatus.BAD_REQUEST):
            self._json({"error": msg}, status)

        def _page(self, name: str):
            """A page in the chosen language, with the icons in it: they are then there also when the program has stopped."""
            html, icons = ((STATIC / f).read_text("utf-8") for f in (name, "icons.svg"))
            data = page(html, chosen(db_path)).replace("<!-- icons.svg -->", icons).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", STATIC_TYPES[".html"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _file(self, path: str | Path, ctype: str | None = None, cache: bool = False):
            try:
                data = Path(path).read_bytes()
            except OSError:
                return self._error(tr("Файлът не може да се прочете"), HTTPStatus.NOT_FOUND)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400" if cache else "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            n = self._number(self.headers.get("Content-Length") or 0, tr("размер"))
            if n > MAX_BODY:
                raise Problem(tr("Заявката е твърде голяма"), HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            if not n:
                return {}
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, RecursionError):
                raise Problem(tr("Невалидни данни")) from None
            if not isinstance(body, dict):
                raise Problem(tr("Невалидни данни"))
            return body

        def _local_name(self) -> bool:
            """False when the page came through a domain name. A foreign site can point
            its own name at this computer; it cannot do that with an address."""
            host = urlparse("//" + (self.headers.get("Host") or "")).hostname or ""
            if host == "localhost":
                return True
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return False
            return True

        def _own_page(self) -> bool:
            """False when another web page sent the request. Programs like curl send neither header."""
            origin = self.headers.get("Origin")
            return (self._local_name()
                    and (origin is None or origin == f"http://{self.headers.get('Host')}")
                    and self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none"))

        def _refuse(self):
            self._error(tr("Заявката не е от прозореца на галерията"), HTTPStatus.FORBIDDEN)

        def _window(self):
            """An answer that never ends while the window is open, so that the program
            knows when it is closed. The browser drops it by itself."""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            session.window_opened()
            try:
                self.wfile.write(b": open\n\n")
                self.wfile.flush()
                while True:
                    if select.select([self.connection], [], [], 15)[0]:
                        if not self.connection.recv(1024):
                            return
                    else:
                        self.wfile.write(b": still here\n\n")
                        self.wfile.flush()
            except OSError:
                pass
            finally:
                session.window_closed()

        def _image_row(self, raw_id: str):
            if not raw_id.isdecimal() or len(raw_id) > 18:
                return None
            image_id = int(raw_id)
            conn = self._conn()
            try:
                return db.get_image(conn, image_id)
            finally:
                conn.close()

        def _changed(self, conn, label: str, ids: list[int] | None, tags: list[str] | None, act):
            """Do something with tags so that it can be taken back."""
            step = session.undo.before_tags(conn, label, ids, tags)
            try:
                act()
            except BaseException:
                session.undo.drop(step)
                raise
            kick(full=False, delay=3)  # learn from the new tags
            return self._json({"ok": True, "undo": step, "tags": db.tags_for(conn, ids) if ids is not None else {}})

        # ------------------------------------------------ GET
        def _get(self):
            if not self._local_name():
                return self._refuse()
            url = urlparse(self.path)
            qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
            parts = url.path.strip("/").split("/")

            if url.path in ("/", "/index.html"):
                return self._page("index.html" if session.folders else "start.html")
            if url.path == "/start":
                return self._page("start.html")
            if parts[0] == "static":
                f = static_file("/".join(parts[1:]))
                if f is None:
                    return self._error(tr("Няма такъв файл"), HTTPStatus.NOT_FOUND)
                return self._file(f, STATIC_TYPES[f.suffix])
            if not self._own_page():  # photos, texts and folders are only for the page of the gallery
                return self._refuse()
            if url.path == "/api/window":
                return self._window()
            if url.path == "/api/running":  # asked by a second start of the program
                session.expect_window()
                return self._json({"program": "organize-images", "data": str(Path(db_path).resolve().parent)})
            if url.path == "/api/open":
                return self._json(session.opening)
            if url.path == "/api/folders":
                try:
                    return self._json(list_folder(qs.get("path", "")))
                except ValueError as e:
                    return self._error(said(e))

            if parts[0] in ("thumb", "image") and len(parts) == 2:
                row = self._image_row(parts[1])
                if row is None:
                    return self._error(tr("Няма такава снимка"), HTTPStatus.NOT_FOUND)
                rot = row["rotation"]
                ext = os.path.splitext(row["path"])[1].lower()
                if parts[0] == "image" and not rot and ext not in NOT_IN_BROWSERS:
                    return self._file(row["path"], cache=True)
                # a turned photo is served as a turned copy; the name changes with the rotation.
                # The "w" is for copies on white: older ones of the same photos were on black
                name = f"{row['id']}{'w' if ext in MAY_BE_CLEAR else ''}{f'_{rot}' if rot else ''}.jpg"
                if parts[0] == "image":
                    dest = thumbs / "turned" / name
                    ok = make_thumb(row["path"], dest, row["mtime"], rot, FULL_SIZE)
                else:
                    dest = thumbs / f"{row['id'] // 1000}" / name
                    ok = make_thumb(row["path"], dest, row["mtime"], rot)
                if not ok and not os.path.exists(row["path"]):
                    return self._error(tr("Файлът не е на мястото си"), HTTPStatus.NOT_FOUND)
                if not ok:
                    return self._error(tr("Миниатюрата не може да се създаде"), HTTPStatus.INTERNAL_SERVER_ERROR)
                return self._file(dest, "image/jpeg", cache=True)

            kind = qs.get("kind", "")
            if kind not in ("", *kinds.KINDS):
                raise Problem(tr("Непознат вид"))
            conn = self._conn()
            try:
                if url.path == "/api/images":
                    return self._json(self._images(conn, qs, kind))
                if url.path == "/api/copies":
                    return self._json(db.copies_of(conn, self._number(qs.get("id"), tr("номер на снимка")), session.scope))
                if url.path == "/api/tags":
                    return self._json(db.tag_counts(conn, session.scope, kind))
                if url.path == "/api/tags/all":
                    return self._json(db.all_tags(conn, folder=session.scope))
                if url.path == "/api/tags/photos":
                    return self._json(db.tag_photos(conn, qs.get("tag", "")))
                if url.path == "/api/backups":
                    return self._json({"copies": backup.copies(db_path), "folder": str(backup.folder(db_path)), "error": session.backup_error})
                if url.path == "/api/export":
                    return self._export(conn)
                if url.path == "/api/counts":
                    return self._json(db.view_counts(conn, session.scope, kind))
                if url.path == "/api/kinds":
                    return self._json(kinds.counts(conn, session.scope))
                if url.path == "/api/roots":
                    return self._json(db.roots(conn))
                if url.path == "/api/start":
                    return self._json({**session.choices(conn), "busy": session.busy, "backup_error": session.backup_error, "skipped": session.skipped, "version": __version__})
                if url.path == "/api/auto":
                    status = dict(tagger.status) if tagger else {"state": "off", "message": tr("Изключено")}
                    settings = db.get_settings(conn)
                    return self._json({"status": status, "settings": settings, "claude": verify.available()[0],
                                       "kind_dropped": int((conn.execute("SELECT value FROM settings WHERE key = 'by_kind_dropped'").fetchone() or ["0"])[0]),
                                       "ocr": ocr.status(conn, settings, session.scope, session.models),
                                       "duplicates": session.finder.status, "folders": session.folders, "checked": session.checked,
                                       "models": session.models.states(), "download": session.models.progress if session.models.getting else None,
                                       "search": {"ready": session.models.loaded(*SEARCH), "texts": meaning.ready(conn)}})
                if url.path == "/api/ocr/estimate":
                    # how many photos other OCR settings would read, before saving them
                    settings = {**db.get_settings(conn), "ocr_enabled": "1",
                                **{k: qs[k] for k in ("ocr_scope", "ocr_tags", "ocr_reader") if k in qs}}
                    return self._json(ocr.status(conn, settings, session.scope, session.models))
                if parts[:2] == ["api", "text"] and len(parts) == 3 and parts[2].isdigit():
                    image_id = int(parts[2])
                    img = db.get_image(conn, image_id)
                    return self._json({**ocr.text_of(conn, image_id), "verify": verify.status(image_id),
                                       "can_verify": db.get_settings(conn)["opus_enabled"] == "1" and verify.available()[0],
                                       "previous": img is not None and verify.previous_file(db_path, img["path"]).is_file()})
                if url.path == "/api/rules":
                    return self._json(ocr.rules(conn))
                if url.path == "/api/vocab":
                    return self._json(db.vocab(conn))
            finally:
                conn.close()
            self._error(tr("Няма такъв адрес"), HTTPStatus.NOT_FOUND)

        def _images(self, conn, qs: dict, kind: str) -> dict:
            news = session.finder.status["news"]  # read first: what is found meanwhile is new to the page
            q, mode = qs.get("q", ""), qs.get("mode", "exact")
            if mode not in ("exact", "meaning"):
                raise Problem(tr("Непознат начин на търсене"))
            view = {"untagged": qs.get("untagged") == "1", "review": qs.get("review") == "1", "check_text": qs.get("check_text") == "1",
                    "folder": session.scope, "kind": kind, "suggest": qs.get("suggest", ""), "chance": qs.get("chance", "")}
            if view["chance"] not in db.CHANCES:
                raise Problem(tr("Непозната група предложения"))
            part = {"offset": self._number(qs.get("offset", 0), tr("номер")), "limit": min(self._number(qs.get("limit", 200), tr("брой")), 1000)}
            description, filters = db.split_query(q)
            if not any(map(str.isalnum, description)):
                description = ""
            if mode == "meaning" and description and qs.get("duplicates") != "1" and not qs.get("like"):  # these two have an order of their own
                ranked, without = session.ranker.rank(conn, description, again=qs.get("again") == "1", name=qs.get("order", ""))
                shown, sure = ranked.show(db.matching(conn, filters, **view))
                found = db.search(conn, folder=session.scope, among=shown, **part)
                why = ranker.reasons(conn, ranked, found["items"])
                for item in found["items"]:
                    item["why"] = why.get(item["id"])
                asked = db.parse_query(q)
                found.update({key: [f"{field}:{term}" if field else term for field, term in terms] for key, terms in zip(("include", "exclude"), asked)})
                return {**found, "marks": db.marks([t for t in asked[0] if t[1] not in words.STOP] or asked[0]), "mode": mode, "sure": sure, "order": ranked.name,
                        "without": without, "ready": meaning.ready(conn), "corrected": ranker.corrected(conn, ranked, shown), "news": news}
            found = db.search(conn, q, **view, **part, duplicates=qs.get("duplicates") == "1", sort=qs.get("sort", "newest"),
                              among=autotag.similar(conn, self._number(qs["like"], tr("номер на снимка")), session.scope, kind) if qs.get("like") else None)
            return {**found, "mode": "exact" if description else "", "news": news}

        def _export(self, conn):
            data = backup.export(conn)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="gallery-export-{datetime.now():%Y-%m-%d}.zip"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        # ------------------------------------------------ POST
        def _post(self):
            # a form on another page can send anything but this type without asking the browser first
            if not self._own_page() or self.headers.get_content_type() != "application/json":
                return self._refuse()
            body = self._body()
            path = urlparse(self.path).path
            if path == "/api/open":
                folders = body.get("paths", [body.get("path")])  # one, or several to be seen together
                if not isinstance(folders, list) or not folders:
                    return self._error(tr("Изберете папка"))
                if not all(isinstance(f, str) and os.path.isabs(f) for f in folders):
                    return self._error(tr("Напишете целия път до папката"))
                session.open(folders)
                return self._json({"ok": True})
            if path == "/api/open/cancel":
                session.cancel()
                return self._json({"ok": True})
            if path == "/api/backups/restore":
                try:
                    session.restore(self._words(body, "name"))
                except ValueError as e:
                    raise Problem(said(e)) from None
                shutil.rmtree(thumbs, ignore_errors=True)  # the small copies are kept by number, and the numbers may differ now
                return self._json({"ok": True, "folders": session.folders})
            if path == "/api/quit":
                self._json({"ok": True})
                self.wfile.flush()
                return session.stop()
            conn = self._conn()
            try:
                if path in ("/api/tags/add", "/api/tags/remove", "/api/tags/confirm", "/api/tags/unconfirm"):
                    ids, tags = self._ids(conn, body), self._tag_list(body)
                    if not tags and path != "/api/tags/confirm":  # confirming without a tag is for all of them
                        raise Problem(tr("Въведете таг"))
                    chance = body.get("chance", "")  # of the suggestions only the "sure" ones, or the ones to "check"
                    if chance not in db.CHANCES:
                        raise Problem(tr("Невалидни данни"))
                    names = ", ".join(tags)
                    label, act = {
                        "/api/tags/add": (tr("добавяне: {tags}", tags=names), db.add_tags),
                        "/api/tags/remove": (tr("махане: {tags}", tags=names), db.remove_tags),
                        "/api/tags/confirm": (tr("потвърждаване: {tags}", tags=names) if tags else tr("потвърждаване"), lambda *a: db.confirm_auto(*a, chance=chance)),
                        "/api/tags/unconfirm": (tr("връщане за преглед: {tags}", tags=names), db.unconfirm_auto),
                    }[path]
                    return self._changed(conn, label, ids, tags or None,
                                         lambda: act(conn, ids, tags))
                if path == "/api/tags/decide":  # the answers for one suggested tag on many photos at once
                    tags = self._tag_list(body)
                    if len(tags) != 1:
                        raise Problem(tr("Въведете таг"))
                    yes, no = (self._ids(conn, body, k) if body.get(k) else [] for k in ("yes", "no"))
                    if not yes and not no:
                        raise Problem(tr("Изберете снимки"))

                    def decide():
                        if yes:
                            db.confirm_auto(conn, yes, tags)
                        if no:
                            db.remove_tags(conn, no, tags)
                    return self._changed(conn, tr("преглед на {tag}", tag=tags[0]), [*yes, *no], tags, decide)
                if path == "/api/tags/rename":
                    old, new = " ".join(self._words(body, "old").split()).lower(), db.normalize_tag(self._words(body, "new"))
                    if not old or not new:
                        raise Problem(tr("Въведете ново име"))
                    return self._changed(conn, tr("преименуване на {tag}", tag=old), None, [old, new], lambda: db.rename_tag(conn, old, new))
                if path == "/api/tags/affected":  # asked before a merge or a delete
                    return self._json(db.affected(conn, self._tag_names(body), session.scope))
                if path == "/api/tags/merge":
                    names, into = self._tag_names(body), db.normalize_tag(self._words(body, "into"))
                    if not into:
                        raise Problem(tr("Въведете име"))
                    return self._changed(conn, tr("сливане в {tag}", tag=into), None, list(dict.fromkeys([*names, into])), lambda: db.merge_tags(conn, names, into))
                if path == "/api/tags/delete":
                    names = self._tag_names(body)
                    label = names[0] if len(names) == 1 else tr("{n} таг|{n} тага", n=len(names))
                    return self._changed(conn, tr("изтриване на {tag}", tag=label), None, names, lambda: db.delete_tags(conn, names))
                if path == "/api/undo":
                    try:
                        done = session.undo.run(conn, None if body.get("id") is None else self._number(body["id"]))
                    except ValueError as e:
                        raise Problem(said(e)) from None
                    kick(full=done["turned"], delay=3)
                    return self._json({"ok": True, **done, "kinds": kinds.of(conn, done["ids"]) if done["kinds"] else {},
                                       "rotation": db.rotations(conn, done["ids"]) if done["turned"] else {},
                                       "tags": {} if done["global"] or done["kinds"] or done["turned"] else db.tags_for(conn, done["ids"])})
                if path == "/api/kind":
                    ids, kind = self._ids(conn, body), self._words(body, "kind")
                    step = session.undo.before_kinds(conn, tr("смяна на вида"), ids)
                    try:
                        kinds.set_kind(conn, ids, kind)
                    except ValueError as e:
                        session.undo.drop(step)
                        raise Problem(said(e)) from None
                    if kind == "auto" and (tagger is None or not tagger.ok):
                        kinds.classify(conn)
                    kick(full=False, delay=2)  # other rules apply now
                    return self._json({"ok": True, "undo": step, "kinds": kinds.of(conn, ids)})
                if path == "/api/backups":
                    backup.make(conn, db_path)
                    return self._json({"ok": True, "copies": backup.copies(db_path)})
                if path == "/api/rotate":
                    ids, degrees = self._ids(conn, body), self._number(body.get("degrees", 90), tr("ъгъл"), -360)
                    step = session.undo.before_turn(conn, tr("завъртане"), ids)
                    rotation = db.rotate(conn, ids, degrees)
                    kick(full=True, delay=2)  # recognise again, after a burst of turns
                    return self._json({"ok": True, "undo": step, "rotation": rotation})
                if path == "/api/roots":
                    try:
                        if not self._words(body, "path").strip():
                            raise Problem(tr("Напишете пътя до папката"))
                        root = db.add_root(conn, body["path"])
                        with session.scan_lock:
                            stats = db.scan_root(conn, root)
                    except ValueError as e:
                        return self._error(said(e))
                    kick(full=True)
                    return self._json({"ok": True, "root": root, "stats": stats})
                if path == "/api/show":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                        raise Problem(tr("Невалидни данни"))
                    try:
                        session.show(conn, paths)
                    except ValueError as e:
                        return self._error(said(e))
                    return self._json({"ok": True})
                if path == "/api/roots/remove":
                    session.forget(conn, self._words(body, "path"))
                    kick(full=False)
                    return self._json({"ok": True})
                if path == "/api/scan":
                    try:
                        stats = session.scan_again(conn)
                    except ValueError as e:
                        return self._error(said(e))
                    stats["texts"] = ocr.sync_files(conn)
                    kick(full=True)
                    return self._json({"ok": True, "stats": stats})
                if path == "/api/search/ready":  # somebody begins to type: the models are loaded meanwhile
                    session.models.searching()
                    return self._json({"ok": True, "without": session.ranker.without(conn)})
                if path == "/api/models/download":
                    settings = db.get_settings(conn)
                    wanted = [*(SEARCH if settings["meaning_enabled"] == "1" else ()),
                              *(["reader"] if settings["ocr_enabled"] == "1" and settings["ocr_reader"] == "ppocr" else ())]
                    if "keys" in body:  # from the settings, where these may not be saved yet
                        wanted = body["keys"]
                        if not isinstance(wanted, list) or not set(map(str, wanted)) <= set(NAMES):
                            raise Problem(tr("Няма такъв модел"))
                    session.models.download(wanted, then=lambda: kick(full=True))
                    return self._json({"ok": True, "models": session.models.states()})
                if path == "/api/auto/run":
                    kick(full=True)
                    return self._json({"ok": True})
                if path == "/api/ocr/run":
                    if not ocr.chosen(db.get_settings(conn), session.models):
                        return self._error(ocr.available()[1])
                    if tagger is None or not tagger.ok:
                        return self._error(tr("Фоновата обработка е изключена. Пуснете галерията без --no-auto."))
                    ocr.request(conn, self._ids(conn, body))
                    kick(full=False)
                    return self._json({"ok": True})
                if path.startswith("/api/text/") and path[len("/api/text/"):].isdigit():
                    text = body.get("text")
                    if not isinstance(text, str):
                        return self._error(tr("Няма текст"))
                    try:
                        result = ocr.save_text(conn, int(path[len("/api/text/"):]), text, bool(body.get("reviewed")))
                    except ValueError as e:
                        return self._error(said(e))
                    except OSError as e:
                        return self._error(tr("Текстът не може да се запише: {why}", why=e), HTTPStatus.INTERNAL_SERVER_ERROR)
                    kick(full=False, delay=3)  # the text tags follow the new text
                    return self._json({"ok": True, **result})
                if path.startswith("/api/verify/") and path[len("/api/verify/"):].isdigit():
                    if db.get_settings(conn)["opus_enabled"] != "1":
                        raise Problem(tr("Проверката с Opus е изключена. Включва се от Настройки, раздел Текст."), HTTPStatus.FORBIDDEN)
                    try:
                        job = verify.start(conn, int(path[len("/api/verify/"):]), db_path)
                    except ValueError as e:
                        return self._error(said(e))
                    return self._json({"ok": True, "verify": job})
                if path.startswith("/api/text-previous/") and path[len("/api/text-previous/"):].isdigit():
                    try:
                        verify.put_back(conn, int(path[len("/api/text-previous/"):]), db_path)
                    except ValueError as e:
                        raise Problem(said(e)) from None
                    kick(full=False, delay=3)
                    return self._json({"ok": True})
                if path == "/api/rules":
                    try:
                        ocr.set_rule(conn, self._words(body, "words"), self._words(body, "tag"), body.get("id") and self._number(body["id"]))
                    except ValueError as e:
                        return self._error(said(e))
                    kick(full=False)
                    return self._json({"ok": True, "rules": ocr.rules(conn)})
                if path == "/api/rules/remove":
                    ocr.delete_rule(conn, self._number(body.get("id", 0)))
                    kick(full=False)
                    return self._json({"ok": True, "rules": ocr.rules(conn)})
                if path == "/api/settings":
                    try:
                        db.set_settings(conn, body)
                    except ValueError as e:
                        raise Problem(said(e)) from None
                    if "texts_dir" in body:
                        ocr.sync_files(conn)
                    if "language" in body:
                        write_file(Path(db_path).parent, chosen(db_path))
                    if set(body) != {"language"}:  # the tags have nothing to do with it
                        kick(full=True)
                    return self._json({"ok": True, "settings": db.get_settings(conn)})
                if path == "/api/vocab":
                    try:
                        db.set_vocab(conn, self._words(body, "tag"), self._words(body, "prompt"), bool(body.get("enabled", True)))
                    except ValueError as e:
                        return self._error(said(e))
                    kick(full=False)
                    return self._json({"ok": True, "vocab": db.vocab(conn)})
                if path == "/api/vocab/remove":
                    db.delete_vocab(conn, self._words(body, "tag"))
                    kick(full=False)
                    return self._json({"ok": True, "vocab": db.vocab(conn)})
            finally:
                conn.close()
            self._error(tr("Няма такъв адрес"), HTTPStatus.NOT_FOUND)

    return Handler


def serve(db_path: Path, thumbs: Path, host: str, port: int, session: Session | None = None) -> ThreadingHTTPServer:
    session = session or Session(db_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(db_path, thumbs, session))
    httpd.daemon_threads = True
    session.stop = httpd.shutdown
    return httpd
