"""Safety copies of the database, going back to one of them, and the export.

The tags, confirmations and corrections are hours of work by hand in one file.
A copy is a normal SQLite file and can be opened without this program. The .md
texts are files of their own (see ocr.py) and are not in the copies, only in
the export.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path

from .lang import say, tr

KEEP_LAST = 7    # the newest automatic copies
KEEP_DAYS = 14   # and the newest one of each of the last days with a copy
REASONS = {"auto": tr("Автоматично"), "hand": tr("Направено от вас"), "restore": tr("Преди връщане"), "update": tr("Преди обновяване")}
_NAME = re.compile(r"^.+-(\d{8}-\d{6})(?:-\d+)?-(auto|hand|restore|update)\.db$")


def folder(db_path: str | os.PathLike) -> Path:
    return Path(db_path).resolve().parent / "backups"


def _free_name(where: Path, stem: str, reason: str) -> Path:
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    n, path = 1, where / f"{stem}-{stamp}-{reason}.db"
    while path.exists():
        n += 1
        path = where / f"{stem}-{stamp}-{n}-{reason}.db"
    return path


def _copy(conn: sqlite3.Connection, dest: Path) -> Path:
    """A complete and checked copy, or no file at all."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    try:
        out = sqlite3.connect(tmp)
        try:
            conn.backup(out)
            out.execute("PRAGMA journal_mode = DELETE")  # one file, nothing beside it
            if (why := out.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
                raise sqlite3.DatabaseError(tr("копието е повредено: {why}", why=why))
        finally:
            out.close()
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def before_update(conn: sqlite3.Connection, db_path: str | os.PathLike) -> Path:
    """Next to the database itself, and never deleted by the program."""
    path = Path(db_path).resolve()
    return _copy(conn, _free_name(path.parent, path.stem, "update"))


def make(conn: sqlite3.Connection, db_path: str | os.PathLike, reason: str = "hand") -> Path:
    path = _copy(conn, _free_name(folder(db_path), Path(db_path).stem, reason))
    _prune(db_path, reason)
    return path


def _prune(db_path: str | os.PathLike, reason: str) -> None:
    if reason not in ("auto", "restore"):
        return
    mine = sorted((p for p in folder(db_path).glob("*.db") if (m := _NAME.match(p.name)) and m[2] == reason), reverse=True)
    keep = set(mine[:KEEP_LAST])
    days: dict[str, Path] = {}
    for p in mine:
        days.setdefault(_NAME.match(p.name)[1][:8], p)
    keep.update(list(days.values())[:KEEP_DAYS])
    for p in mine:
        if p not in keep:
            p.unlink(missing_ok=True)


def fingerprint(conn: sqlite3.Connection) -> str:
    """Changes when something made by the user changes. Suggestions do not count:
    they are computed again on every run."""
    h = hashlib.sha256()
    for sql in (
        "SELECT it.image_id, t.name, it.was FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source = 'manual' ORDER BY 1, 2",
        "SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id ORDER BY 1, 2",
        "SELECT id, rotation, CASE kind_by WHEN 'manual' THEN kind END FROM images WHERE rotation != 0 OR kind_by = 'manual' ORDER BY 1",
        "SELECT tag, prompt, enabled FROM vocab ORDER BY 1",
        "SELECT id, words, tag FROM text_rules ORDER BY 1",
        "SELECT name, tag FROM tag_alias ORDER BY 1",
        "SELECT path FROM roots ORDER BY 1",
        "SELECT image_id, text FROM ocr WHERE file_mtime IS NOT NULL ORDER BY 1",
        "SELECT key, value FROM settings WHERE key NOT IN ('backup_state', 'last_folders', 'by_kind_was', 'by_kind_dropped', 'look_scale', 'suggested_by') ORDER BY 1",
    ):
        for row in conn.execute(sql):
            h.update(repr(tuple(row)).encode())
        h.update(b"|")
    return h.hexdigest()


def at_start(conn: sqlite3.Connection, db_path: str | os.PathLike) -> Path | None:
    """A copy when the user's work changed since the last one."""
    now = fingerprint(conn)
    old = conn.execute("SELECT value FROM settings WHERE key = 'backup_state'").fetchone()
    if old and old[0] == now and any(folder(db_path).glob("*-auto.db")):
        return None
    if not conn.execute("SELECT 1 FROM images LIMIT 1").fetchone():
        return None  # a new, empty gallery
    path = make(conn, db_path, "auto")
    with conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('backup_state', ?)", (now,))
    return path


def copies(db_path: str | os.PathLike) -> list[dict]:
    """All copies, the newest first."""
    out = []
    db_path = Path(db_path).resolve()
    for p in [*folder(db_path).glob("*.db"), *db_path.parent.glob("*-update.db")]:
        m = _NAME.match(p.name)
        if not m or p.is_symlink():
            continue
        try:
            # immutable: nothing is written, not even a lock file
            c = sqlite3.connect(f"{p.as_uri()}?immutable=1", uri=True)
            try:
                photos = c.execute("SELECT COUNT(*) FROM images WHERE missing = 0").fetchone()[0]
                cols = {r[1] for r in c.execute("PRAGMA table_info(image_tags)")}
                tags = c.execute("SELECT COUNT(*) FROM image_tags" + (" WHERE source = 'manual'" if "source" in cols else "")).fetchone()[0]
            finally:
                c.close()
        except sqlite3.Error:
            continue  # not a copy that can be used
        out.append({"name": p.name, "made": datetime.strptime(m[1], "%Y%m%d-%H%M%S").isoformat(" "), "reason": m[2],
                    "title": REASONS[m[2]], "path": str(p), "size": p.stat().st_size, "photos": photos, "tags": tags})
    return sorted(out, key=lambda c: (c["made"], c["name"]), reverse=True)


def restore(db_path: str | os.PathLike, name: str) -> Path:
    """Put the content of a copy in the database. The present content is copied
    first, so this can be undone the same way. Returns that new copy."""
    from . import db

    chosen = next((c for c in copies(db_path) if c["name"] == name), None)
    if chosen is None:
        raise ValueError(tr("Няма такова копие"))
    conn = db.connect(db_path)
    try:
        saved = make(conn, db_path, "restore")
        language = db.get_settings(conn)["language"]
        src = sqlite3.connect(f"{Path(chosen['path']).as_uri()}?immutable=1", uri=True)
        try:
            src.backup(conn)
        finally:
            src.close()
        # a copy made by an older version; it is itself the safety copy
        db.upgrade(conn, db_path, copy=False)
        if language != db.get_settings(conn)["language"]:  # whoever reads the page now must be able to read it afterwards
            db.set_settings(conn, {"language": language})
        conn.execute("PRAGMA journal_mode = WAL")
    finally:
        conn.close()
    return saved


# ---------------------------------------------------------------- export

README = """Експорт от галерията, {now}

tags.csv      по един ред за всеки таг на снимка: път, таг, вид на тага
gallery.json  всичко, което сте направили: снимки с тагове, махнати тагове,
              завъртане и вид, правила, речник и настройки
texts/        проверените и поправените текстове, както са на диска

Вид на тага: manual е ваш или потвърден, auto, folder, text и file са предложения.
Снимките не са тук. Файловете съдържат лични данни.
"""


def export(conn: sqlite3.Connection) -> bytes:
    """A zip file that can be read without this program."""
    from . import db, ocr

    tags: dict[int, list] = {}
    for r in conn.execute("SELECT it.image_id, t.name, it.source FROM image_tags it JOIN tags t ON t.id = it.tag_id ORDER BY 1, 2"):
        tags.setdefault(r[0], []).append((r[1], r[2]))
    removed: dict[int, list] = {}
    for r in conn.execute("SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id ORDER BY 1, 2"):
        removed.setdefault(r[0], []).append(r[1])
    table = io.StringIO()
    out = csv.writer(table)
    out.writerow(["path", "tag", "source"])
    images = []
    for i in conn.execute("SELECT id, path, taken, missing, rotation, kind, kind_by FROM images ORDER BY path"):
        mine = tags.get(i["id"], [])
        out.writerows([i["path"], t, s] for t, s in mine)
        images.append({"path": i["path"], "taken": i["taken"], "missing": bool(i["missing"]), "rotation": i["rotation"],
                       "kind": i["kind"], "kind_by": i["kind_by"],
                       "tags": [t for t, s in mine if s == "manual"], "suggestions": [t for t, s in mine if s != "manual"],
                       "removed_tags": removed.get(i["id"], [])})
    now = datetime.now()
    data = {"made": now.isoformat(" ", "seconds"), "folders": [r[0] for r in conn.execute("SELECT path FROM roots ORDER BY path")],
            "images": images, "rules": ocr.rules(conn, with_counts=False), "vocabulary": db.vocab(conn), "settings": db.get_settings(conn)}
    box = io.BytesIO()
    with zipfile.ZipFile(box, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", say(tr(README, now=f"{now:%Y-%m-%d %H:%M}"), data["settings"]["language"]))
        z.writestr("tags.csv", "\ufeff" + table.getvalue())  # the mark tells spreadsheets that this is UTF-8
        z.writestr("gallery.json", json.dumps(data, ensure_ascii=False, indent=1))
        root = ocr.texts_root(conn)
        for i in images:
            f = ocr.text_file(root, i["path"])
            if f.is_file():
                z.write(f, "texts/" + f.relative_to(root).as_posix())
    return box.getvalue()
