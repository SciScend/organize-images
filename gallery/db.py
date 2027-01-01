"""SQLite storage: image index, tags and search."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from .lang import LANGUAGES, stored, tr

VERSION = 4  # of the schema, kept in PRAGMA user_version; 0 is every database before it was counted
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
# files the user may miss in the gallery: a scan counts them, so that they do not just vanish
OTHER_EXTS = {**dict.fromkeys((".heic", ".heif", ".avif", ".jxl", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raw"), tr("формат, който още не се чете")),
              **dict.fromkeys((".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp", ".m4v", ".mts"), tr("видео")),
              ".pdf": "PDF"}
BROKEN = tr("повреден файл")

SCHEMA = """
CREATE TABLE IF NOT EXISTS roots (
    id   INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id      INTEGER PRIMARY KEY,
    path    TEXT UNIQUE NOT NULL,
    name    TEXT NOT NULL,
    size    INTEGER NOT NULL,
    mtime   REAL NOT NULL,
    width   INTEGER,
    height  INTEGER,
    taken   TEXT,
    missing INTEGER NOT NULL DEFAULT 0,
    rotation INTEGER NOT NULL DEFAULT 0,  -- degrees clockwise, set by the user; the file is not changed
    kind    TEXT NOT NULL DEFAULT 'photo',   -- 'photo', 'document' or 'other', see kinds.py
    kind_by TEXT NOT NULL DEFAULT ''         -- 'manual': set by the user, never changed automatically
);
CREATE INDEX IF NOT EXISTS idx_images_size ON images(size);  -- a scan looks for moved files by size
CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS image_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_image_tags_tag ON image_tags(tag_id);
-- tags the user removed from a photo; automatic tagging never re-adds them
CREATE TABLE IF NOT EXISTS rejected (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);
CREATE TABLE IF NOT EXISTS embeddings (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    model    TEXT NOT NULL,
    mtime    REAL NOT NULL,
    vec      BLOB NOT NULL
);
-- fingerprint of the whole file, to find exact copies (duplicates.py). It holds only while
-- the size and the date are still those of the file
CREATE TABLE IF NOT EXISTS content (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    size     INTEGER NOT NULL,
    mtime    REAL NOT NULL,
    hash     TEXT NOT NULL
);
-- words the model looks for: Bulgarian tag -> description the model reads
CREATE TABLE IF NOT EXISTS vocab (
    tag     TEXT PRIMARY KEY,
    prompt  TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
-- text read from a photo (OCR); norm is the lowercased text used for search
CREATE TABLE IF NOT EXISTS ocr (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    mtime    REAL NOT NULL,
    text     TEXT NOT NULL,
    norm     TEXT NOT NULL,
    file_mtime REAL,  -- set when the text comes from a .md file (see ocr.py), which Tesseract never overwrites
    review   INTEGER NOT NULL DEFAULT 0,  -- the .md file asks for its text to be checked by hand
    tags     TEXT NOT NULL DEFAULT '',  -- tags chosen by who read the text, from the .md file
    tags_by  TEXT,  -- the model that chose them; NULL when the file has not been asked for tags yet
    reader   TEXT NOT NULL DEFAULT '',  -- who read the text: '' (before version 4), 'tesseract', 'ppocr-1' or 'file'
    tried    TEXT NOT NULL DEFAULT ''   -- the reader of the last try, also when it failed and the old text stayed
);
-- photos the user asked to read, whatever the OCR settings
CREATE TABLE IF NOT EXISTS ocr_requests (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE
);
-- "if the text contains one of these words, add this tag"
CREATE TABLE IF NOT EXISTS text_rules (
    id    INTEGER PRIMARY KEY,
    words TEXT NOT NULL,
    tag   TEXT NOT NULL
);
-- names (of folders and in .md files) that give another tag, after the user renamed it; '' gives none, after a delete
CREATE TABLE IF NOT EXISTS tag_alias (
    name TEXT PRIMARY KEY,
    tag  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---- for the search by meaning. All of this can be computed again from the tables above

-- the words of the texts as stems (words.py); rowid is images.id. Only images with text that are not missing
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(body, tokenize="unicode61 remove_diacritics 0 tokenchars './,:-'");
CREATE VIRTUAL TABLE IF NOT EXISTS words_known USING fts5vocab(words, row);
-- pieces of the texts with their vectors (meaning.py). They hold only while text_index names the model that is in use
CREATE TABLE IF NOT EXISTS text_vectors (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    part     INTEGER NOT NULL,  -- 0, 1, 2, ...
    start    INTEGER NOT NULL,  -- which characters of ocr.text are in the piece
    stop     INTEGER NOT NULL,
    vec      BLOB NOT NULL,     -- 1024 numbers float32, length 1
    PRIMARY KEY (image_id, part)
);
-- how far every text is prepared; a text without a row waits
CREATE TABLE IF NOT EXISTS text_index (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    words    TEXT NOT NULL DEFAULT '',  -- version of the rules for the stems
    vectors  TEXT NOT NULL DEFAULT ''   -- the model of the vectors of its pieces
);
-- vectors of short phrases that are always the same, computed once
CREATE TABLE IF NOT EXISTS phrase_vectors (
    text  TEXT NOT NULL,
    model TEXT NOT NULL,
    vec   BLOB NOT NULL,
    PRIMARY KEY (text, model)
);
-- A mark for every part of the data. It is another one as soon as something in that part changes, whoever changed it,
-- so what is kept in memory is never old. Random and not a counter: after going back to a copy a counter could reach the same number
CREATE TABLE IF NOT EXISTS changed (
    what TEXT PRIMARY KEY,
    mark INTEGER NOT NULL
) WITHOUT ROWID;
INSERT OR IGNORE INTO changed VALUES ('images', random()), ('tags', random()), ('texts', random()), ('looks', random());

CREATE TRIGGER IF NOT EXISTS text_new AFTER INSERT ON ocr BEGIN
    DELETE FROM text_index WHERE image_id = new.image_id;
    UPDATE changed SET mark = random() WHERE what = 'texts';
END;
CREATE TRIGGER IF NOT EXISTS text_other AFTER UPDATE OF text ON ocr WHEN new.text IS NOT old.text BEGIN
    DELETE FROM text_index WHERE image_id = new.image_id;
    UPDATE changed SET mark = random() WHERE what = 'texts';
END;
CREATE TRIGGER IF NOT EXISTS text_gone AFTER DELETE ON ocr BEGIN
    DELETE FROM text_index WHERE image_id = old.image_id;
    DELETE FROM text_vectors WHERE image_id = old.image_id;
    DELETE FROM words WHERE rowid = old.image_id;
    UPDATE changed SET mark = random() WHERE what = 'texts';
END;
-- a missing image (a disk that is not connected) does not count for how rare a word is; its vectors wait for it to come back
CREATE TRIGGER IF NOT EXISTS image_away AFTER UPDATE OF missing ON images WHEN new.missing IS NOT old.missing BEGIN
    DELETE FROM words WHERE rowid = new.id;
    UPDATE text_index SET words = '' WHERE image_id = new.id;
END;
CREATE TRIGGER IF NOT EXISTS index_new   AFTER INSERT ON text_index BEGIN UPDATE changed SET mark = random() WHERE what = 'texts'; END;
CREATE TRIGGER IF NOT EXISTS index_other AFTER UPDATE ON text_index BEGIN UPDATE changed SET mark = random() WHERE what = 'texts'; END;
CREATE TRIGGER IF NOT EXISTS look_new    AFTER INSERT ON embeddings BEGIN UPDATE changed SET mark = random() WHERE what = 'looks'; END;
CREATE TRIGGER IF NOT EXISTS look_other  AFTER UPDATE ON embeddings BEGIN UPDATE changed SET mark = random() WHERE what = 'looks'; END;
CREATE TRIGGER IF NOT EXISTS look_gone   AFTER DELETE ON embeddings BEGIN UPDATE changed SET mark = random() WHERE what = 'looks'; END;
CREATE TRIGGER IF NOT EXISTS tag_new     AFTER INSERT ON image_tags BEGIN UPDATE changed SET mark = random() WHERE what = 'tags'; END;
CREATE TRIGGER IF NOT EXISTS tag_gone    AFTER DELETE ON image_tags BEGIN UPDATE changed SET mark = random() WHERE what = 'tags'; END;
CREATE TRIGGER IF NOT EXISTS tag_moved   AFTER UPDATE OF image_id, tag_id ON image_tags BEGIN UPDATE changed SET mark = random() WHERE what = 'tags'; END;
CREATE TRIGGER IF NOT EXISTS tag_named   AFTER UPDATE OF name ON tags BEGIN UPDATE changed SET mark = random() WHERE what = 'tags'; END;
CREATE TRIGGER IF NOT EXISTS image_new   AFTER INSERT ON images BEGIN UPDATE changed SET mark = random() WHERE what = 'images'; END;
CREATE TRIGGER IF NOT EXISTS image_gone  AFTER DELETE ON images BEGIN UPDATE changed SET mark = random() WHERE what = 'images'; END;
CREATE TRIGGER IF NOT EXISTS image_other AFTER UPDATE OF path, missing, kind, taken, mtime ON images
    WHEN new.path IS NOT old.path OR new.missing IS NOT old.missing OR new.kind IS NOT old.kind OR new.taken IS NOT old.taken OR new.mtime IS NOT old.mtime BEGIN
    UPDATE changed SET mark = random() WHERE what = 'images';
END;
"""

# source of a tag on a photo: 'manual' (set or confirmed by the user),
# 'auto' (recognised by the model or learned from the user's tags), 'folder',
# 'text' (a rule matched the text read from the photo, or the text is like that
# of photos you tagged), 'file' (chosen by a model that read the document and
# written in its .md file). For automatic tags, score is the confidence shown to
# the user (0..1, NULL when there is none) and note says where the tag came from.
# A confirmed automatic tag becomes 'manual' and keeps its old source in `was`,
# so that it can be turned back into a suggestion.
AUTO_SOURCES = ("auto", "folder", "text", "file")

# Common Bulgarian endings (articles, plurals): "вилата" is a form of "вила".
_BG_ENDINGS = ("ите", "ата", "ята", "ото", "ето", "ът", "ят", "та", "то", "те", "и", "а", "я", "е", "о")


def connect(db_path: str | os.PathLike) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # SQLite's LOWER() only folds ASCII; Python folds Cyrillic too.
    conn.create_function("pylower", 1, lambda s: s.lower() if s is not None else None, deterministic=True)
    upgrade(conn, db_path)
    return conn


_upgrade_lock = threading.Lock()


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def upgrade(conn: sqlite3.Connection, db_path: str | os.PathLike, copy: bool = True) -> None:
    """Bring the database to the present schema. An existing one is copied first, and
    when the copy cannot be made, nothing is changed. All steps are one transaction."""
    if _version(conn) >= VERSION:
        return
    with _upgrade_lock:
        if _version(conn) >= VERSION:
            return
        if copy and conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            from . import backup

            backup.before_update(conn, db_path)
        try:
            conn.executescript("BEGIN IMMEDIATE;" + SCHEMA)
            if _version(conn) < VERSION:  # another copy of the program may have been faster
                _migrate(conn)
                conn.execute(f"PRAGMA user_version = {VERSION}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _migrate(conn: sqlite3.Connection) -> None:
    """Steps from any older schema. They only add, and running them again changes nothing."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(image_tags)")}
    if "source" not in cols:
        conn.execute("ALTER TABLE image_tags ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
        conn.execute("ALTER TABLE image_tags ADD COLUMN score REAL")
    if "note" not in cols:
        conn.execute("ALTER TABLE image_tags ADD COLUMN note TEXT")
        # score used to hold the model's raw probability; it is now a confidence
        # shown to the user, and the next run fills it in again
        conn.execute("UPDATE image_tags SET score = NULL WHERE source != 'manual'")
    if "was" not in cols:
        conn.execute("ALTER TABLE image_tags ADD COLUMN was TEXT")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(images)")}
    if "rotation" not in cols:
        conn.execute("ALTER TABLE images ADD COLUMN rotation INTEGER NOT NULL DEFAULT 0")
    if "kind" not in cols:
        conn.execute("ALTER TABLE images ADD COLUMN kind TEXT NOT NULL DEFAULT 'photo'")
        conn.execute("ALTER TABLE images ADD COLUMN kind_by TEXT NOT NULL DEFAULT ''")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ocr)")}
    if "file_mtime" not in cols:
        conn.execute("ALTER TABLE ocr ADD COLUMN file_mtime REAL")
        conn.execute("ALTER TABLE ocr ADD COLUMN review INTEGER NOT NULL DEFAULT 0")
    if "tags_by" not in cols:
        conn.execute("ALTER TABLE ocr ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE ocr ADD COLUMN tags_by TEXT")
    if "reader" not in cols:
        conn.execute("ALTER TABLE ocr ADD COLUMN reader TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE ocr ADD COLUMN tried TEXT NOT NULL DEFAULT ''")
    if not conn.execute("SELECT 1 FROM settings WHERE key = 'vocab_seeded'").fetchone():
        from .vocabulary import DEFAULT_VOCAB

        conn.executemany("INSERT OR IGNORE INTO vocab(tag, prompt) VALUES (?, ?)", DEFAULT_VOCAB)
        conn.execute("INSERT INTO settings VALUES ('vocab_seeded', '1')")
    # one folder could be open before, now several
    if last := conn.execute("SELECT value FROM settings WHERE key = 'last_folder'").fetchone():
        _keep_last(conn, [last[0]])
        conn.execute("DELETE FROM settings WHERE key = 'last_folder'")
    for i, name in conn.execute("SELECT id, name FROM images WHERE taken IS NULL").fetchall():
        if taken := date_from_name(name):
            conn.execute("UPDATE images SET taken = ? WHERE id = ?", (taken, i))
    # tags written with quotes could not be found by a search; they join the ones without
    names = {r[0] for r in conn.execute("SELECT name FROM tags UNION SELECT tag FROM vocab UNION SELECT tag FROM text_rules")}
    for name in sorted(names):
        clean = normalize_tag(name)
        if clean and clean != name:
            _rename(conn, name, clean)


# ---------------------------------------------------------------- settings

DEFAULT_SETTINGS = {
    "auto_enabled": "1",
    "vocab_threshold": "0.01",   # SigLIP probability; see .ai/reports for calibration
    "max_auto_tags": "5",
    "learn_enabled": "1",
    "learn_min_examples": "3",
    "learn_similarity": "0.85",  # cosine similarity to the nearest photo you tagged
    "folder_enabled": "1",
    "by_kind_enabled": "1",      # documents learn from text only, photos from their looks only, other images from both
    "ocr_enabled": "0",          # reading text is slower, so the user switches it on
    "ocr_reader": "ppocr",       # 'ppocr', when its files are on this computer (reader.py), or 'tesseract'
    "ocr_scope": "tags",         # 'tags': only photos with one of ocr_tags; 'all'
    "ocr_tags": "документ, фактура, скрийншот",
    "text_learn_enabled": "1",
    "text_learn_confidence": "0.5",  # 1.0 = as close to the examples as they are to each other
    "suggest_chance": "0.4",     # a tag that is less likely is not suggested for a document (suggest.py)
    "meaning_enabled": "1",      # search by meaning, when its models are on this computer
    "opus_enabled": "0",         # "Провери с Opus" sends a photo and its text out of this computer
    "language": "bg",            # of the interface only: lang.py
    "texts_dir": "",             # folder of the .md text files; "" = texts/ next to the database
}


def get_settings(conn: sqlite3.Connection) -> dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    out.update({r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings") if r[0] in DEFAULT_SETTINGS})
    return out


def _check_setting(key: str, value: str) -> bool:
    try:
        if key in ("vocab_threshold", "learn_similarity", "text_learn_confidence", "suggest_chance"):
            return 0 <= float(value) <= 1
        if key in ("max_auto_tags", "learn_min_examples"):
            return 1 <= int(value) <= 100
    except ValueError:
        return False
    if key.endswith("_enabled"):
        return value in ("0", "1")
    if key == "ocr_scope":
        return value in ("tags", "all")
    if key == "ocr_reader":
        return value in ("ppocr", "tesseract")
    if key == "language":
        return value in LANGUAGES
    if key == "texts_dir":
        return not value.strip() or Path(value.strip()).expanduser().is_absolute()
    return True


def set_settings(conn: sqlite3.Connection, values: dict) -> None:
    """Raises ValueError and keeps all old values when one of the new ones cannot be used."""
    for k, v in values.items():
        if k in DEFAULT_SETTINGS and not _check_setting(k, str(v)):
            raise ValueError(tr("Напишете целия път до папката за текстовете") if k == "texts_dir" else tr("Невалидна стойност на настройката {name}", name=k))
    with conn:
        for k, v in values.items():
            if k in DEFAULT_SETTINGS:
                conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, str(v)))


def last_folders(conn: sqlite3.Connection) -> list[str]:
    """The folders that were chosen last, also the ones that are not there now."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'last_folders'").fetchone()
    return json.loads(row[0]) if row else []


def set_last_folders(conn: sqlite3.Connection, paths: Sequence[str]) -> None:
    with conn:
        _keep_last(conn, paths)


def _keep_last(conn: sqlite3.Connection, paths: Sequence[str]) -> None:
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('last_folders', ?)", (json.dumps(list(paths), ensure_ascii=False),))


# ---------------------------------------------------------------- vocabulary

def vocab(conn: sqlite3.Connection) -> list[dict]:
    return [
        {"tag": r[0], "prompt": r[1], "enabled": bool(r[2])}
        for r in conn.execute("SELECT tag, prompt, enabled FROM vocab ORDER BY tag")
    ]


def set_vocab(conn: sqlite3.Connection, tag: str, prompt: str = "", enabled: bool = True) -> None:
    tag = normalize_tag(tag)
    if not tag:
        raise ValueError(tr("Празна дума"))
    prompt = " ".join(prompt.split()) or f"снимка на {tag}"
    with conn:
        conn.execute("INSERT OR REPLACE INTO vocab(tag, prompt, enabled) VALUES (?, ?, ?)", (tag, prompt, int(enabled)))


def delete_vocab(conn: sqlite3.Connection, tag: str) -> None:
    with conn:
        conn.execute("DELETE FROM vocab WHERE tag = ?", (normalize_tag(tag),))


# ---------------------------------------------------------------- tags

def normalize_tag(raw: str) -> str:
    """Lowercase, trim, collapse spaces, drop a leading '#' and quotes. A straight quote
    marks a phrase in the search, so a tag that keeps one could not be found."""
    tag = " ".join(raw.replace('"', " ").lower().split()).lstrip("#").strip(" ,;")
    if m := re.fullmatch("[\u201e\u201c\u00ab]([^\u201e\u201c\u201d\u00ab\u00bb]*)[\u201c\u201d\u00bb]", tag):
        tag = m[1].strip(" ,;")
    return tag


def split_tags(text: str) -> list[str]:
    """Split user input like 'бойлер, вила' into normalized tags."""
    out = []
    for part in re.split(r"[,;\n]+", text):
        tag = normalize_tag(part)
        if tag and tag not in out:
            out.append(tag)
    return out


def _tag_id(conn: sqlite3.Connection, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()[0]


def add_tags(conn: sqlite3.Connection, image_ids: list[int], tags: list[str]) -> None:
    """Tag photos by hand. Also confirms a matching automatic tag."""
    with conn:
        for tag in {normalize_tag(t) for t in tags} - {""}:
            tid = _tag_id(conn, tag)
            rows = [(int(i), tid) for i in image_ids]
            conn.executemany(
                "INSERT INTO image_tags(image_id, tag_id, source) VALUES (?, ?, 'manual') "
                "ON CONFLICT(image_id, tag_id) DO UPDATE SET source = 'manual', score = NULL, note = NULL, was = NULL",
                rows,
            )
            conn.executemany("DELETE FROM rejected WHERE image_id = ? AND tag_id = ?", rows)
            conn.execute("DELETE FROM tag_alias WHERE name = ? AND tag = ''", (tag,))  # a deleted tag is wanted again


# A suggestion is sure when a model has chosen it after reading the document, or when its chance is at least so high; that is
# known only for the documents, and only when suggest.py has made the suggestions. Measured, see docs/tagging-report.md.
SURE = 0.8
_IS_SURE = (f"(source = 'file' OR source = 'text' AND score >= {SURE} "
            "AND EXISTS (SELECT 1 FROM settings WHERE key = 'suggested_by' AND value != ''))")
CHANCES = {"": "", "sure": f"AND {_IS_SURE}", "check": f"AND {_IS_SURE} IS NOT 1"}  # the two groups of the review


def confirm_auto(conn: sqlite3.Connection, image_ids: list[int], tags: list[str] | None = None, chance: str = "") -> None:
    """Turn automatic tags into confirmed ones (all of them, or only `tags`). chance: only the "sure" ones, or the ones to "check"."""
    with conn:
        marks = ",".join("?" * len(image_ids))
        sql = f"UPDATE image_tags SET was = source, source = 'manual' WHERE image_id IN ({marks}) AND source != 'manual'"
        params: list = [int(i) for i in image_ids]
        if tags:
            sql += f" AND tag_id IN (SELECT id FROM tags WHERE name IN ({','.join('?' * len(tags))}))"
            params += [normalize_tag(t) for t in tags]
        conn.execute(f"{sql} {CHANCES[chance]}", params)


def unconfirm_auto(conn: sqlite3.Connection, image_ids: list[int], tags: list[str]) -> None:
    """Turn confirmed automatic tags back into suggestions. Tags typed by hand stay."""
    with conn:
        conn.execute(
            f"UPDATE image_tags SET source = was, was = NULL WHERE image_id IN ({','.join('?' * len(image_ids))}) "
            f"AND source = 'manual' AND was IS NOT NULL "
            f"AND tag_id IN (SELECT id FROM tags WHERE name IN ({','.join('?' * len(tags))}))",
            [int(i) for i in image_ids] + [normalize_tag(t) for t in tags],
        )


def remove_tags(conn: sqlite3.Connection, image_ids: list[int], tags: list[str]) -> None:
    """Remove tags. Automatic tagging will not put them back on these photos."""
    with conn:
        for tag in {normalize_tag(t) for t in tags}:
            row = conn.execute("SELECT id FROM tags WHERE name = ?", (tag,)).fetchone()
            if row:
                pairs = [(int(i), row[0]) for i in image_ids]
                conn.executemany("DELETE FROM image_tags WHERE image_id = ? AND tag_id = ?", pairs)
                conn.executemany("INSERT OR IGNORE INTO rejected(image_id, tag_id) VALUES (?, ?)", pairs)


def rename_tag(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Rename a tag; if the new name already exists, the two are merged."""
    merge_tags(conn, [" ".join(old.split()).lower()], new)


def merge_tags(conn: sqlite3.Connection, names: list[str], into: str) -> None:
    """All these tags become one, which may be one of them, another tag or a new name."""
    into = normalize_tag(into)
    with conn:
        for old in names:
            if old and into and old != into:
                _rename(conn, old, into)


def _rename(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Also in the vocabulary, the rules, the names of folders and the .md files, or the old tag would come back."""
    row = conn.execute("SELECT id FROM tags WHERE name = ?", (old,)).fetchone()
    if row:
        new_id = _tag_id(conn, new)
        conn.execute(
            "INSERT INTO image_tags(image_id, tag_id, source, score, note, was) "
            "SELECT image_id, ?, source, score, note, was FROM image_tags WHERE tag_id = ? "
            "ON CONFLICT(image_id, tag_id) DO UPDATE SET source = 'manual', score = NULL, note = NULL, was = excluded.was "
            "WHERE excluded.source = 'manual' AND image_tags.source != 'manual'",
            (new_id, row[0]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO rejected(image_id, tag_id) SELECT image_id, ? FROM rejected WHERE tag_id = ?",
            (new_id, row[0]),
        )
        # of two merged tags one may be on the photo and the other removed from it: the photo keeps the tag
        conn.execute("DELETE FROM rejected WHERE tag_id = ? AND image_id IN "
                     "(SELECT image_id FROM image_tags WHERE tag_id = ? AND source = 'manual')", (new_id, new_id))
        conn.execute("DELETE FROM tags WHERE id = ?", (row[0],))
    conn.execute("INSERT OR IGNORE INTO vocab(tag, prompt, enabled) SELECT ?, prompt, enabled FROM vocab WHERE tag = ?", (new, old))
    conn.execute("DELETE FROM vocab WHERE tag = ?", (old,))
    conn.execute("UPDATE text_rules SET tag = ? WHERE tag = ?", (new, old))
    conn.execute("UPDATE tag_alias SET tag = ? WHERE tag = ?", (new, old))
    conn.execute("DELETE FROM tag_alias WHERE name = ?", (new,))
    if (name := normalize_tag(old)) != new:
        conn.execute("INSERT OR REPLACE INTO tag_alias(name, tag) VALUES (?, ?)", (name, new))


def delete_tag(conn: sqlite3.Connection, name: str) -> int:
    return delete_tags(conn, [name])


def delete_tags(conn: sqlite3.Connection, names: list[str]) -> int:
    """Take these tags off all photos. They are not suggested again: their rules go, their words in
    the vocabulary are switched off, and a folder or a .md file with such a name gives no tag."""
    n = 0
    with conn:
        for name in (" ".join(name.split()).lower() for name in names):
            row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
            if not row:
                continue
            conn.execute("INSERT OR IGNORE INTO rejected(image_id, tag_id) SELECT image_id, tag_id FROM image_tags WHERE tag_id = ?", (row[0],))
            n += conn.execute("DELETE FROM image_tags WHERE tag_id = ?", (row[0],)).rowcount
            conn.execute("UPDATE vocab SET enabled = 0 WHERE tag = ?", (name,))
            conn.execute("DELETE FROM text_rules WHERE tag = ?", (name,))
            conn.execute("UPDATE tag_alias SET tag = '' WHERE tag = ?", (name,))
            conn.execute("INSERT OR REPLACE INTO tag_alias(name, tag) VALUES (?, '')", (normalize_tag(name),))
    return n


_NEWEST = "COALESCE(i.taken, datetime(i.mtime, 'unixepoch')) DESC, i.path"


def all_tags(conn: sqlite3.Connection, thumbs: int = 4, folder: Folder = "") -> list[dict]:
    """Every tag that is on a photo in any folder, for putting the tags in order. `gone` of its photos
    are not there now, and `away` are outside the open folders. `new`: Opus made it up and the user has
    not used the name yet. `thumbs` are the first few photos, the ones that wait for an answer before
    the others."""
    here, params = in_folder(folder)
    out = {r[0]: {"name": r[1], "count": r[2], "auto": r[3], "gone": r[4], "away": r[5], "rules": r[6], "vocab": bool(r[7]), "new": bool(r[8]), "thumbs": []}
           for r in conn.execute(
        "SELECT t.id, t.name, COUNT(*), SUM(it.source != 'manual'), SUM(i.missing), "
        f"SUM(i.missing = 0 AND NOT {here}), "
        "(SELECT COUNT(*) FROM text_rules WHERE tag = t.name), (SELECT COUNT(*) FROM vocab WHERE tag = t.name AND enabled = 1), "
        "SUM(it.source != 'file') = 0 AND MAX(it.image_id IN (SELECT image_id FROM ocr WHERE tags_by LIKE 'opus%')) "
        "AND t.name NOT IN (SELECT tag FROM vocab UNION SELECT tag FROM text_rules UNION SELECT tag FROM tag_alias) "
        "FROM tags t JOIN image_tags it ON it.tag_id = t.id JOIN images i ON i.id = it.image_id "
        "GROUP BY t.id ORDER BY t.name", params)}
    for r in conn.execute(
        "SELECT tag_id, id, mtime, rotation FROM (SELECT it.tag_id, i.id, i.mtime, i.rotation, "
        f"ROW_NUMBER() OVER (PARTITION BY it.tag_id ORDER BY it.source = 'manual', {_NEWEST}) AS n "
        "FROM image_tags it JOIN images i ON i.id = it.image_id WHERE i.missing = 0) WHERE n <= ? ORDER BY tag_id, n", (thumbs,)):
        out[r[0]]["thumbs"].append({"id": r[1], "v": int(r[2]), "rotation": r[3]})
    return list(out.values())


def tag_photos(conn: sqlite3.Connection, name: str) -> list[dict]:
    """Every photo with this tag, in any folder, and why it has it. The suggestions come first."""
    return [{"id": r["id"], "name": r["name"], "path": r["path"], "width": r["width"], "height": r["height"],
             "rotation": r["rotation"], "v": int(r["mtime"]), "auto": r["source"] != "manual", "confirmed": r["was"] is not None,
             "info": {"source": r["was"] or r["source"], "score": r["score"], "note": stored(r["note"])}}
            for r in conn.execute(
        "SELECT i.id, i.name, i.path, i.width, i.height, i.rotation, i.mtime, it.source, it.score, it.note, it.was FROM image_tags it "
        "JOIN tags t ON t.id = it.tag_id JOIN images i ON i.id = it.image_id "
        f"WHERE t.name = ? AND i.missing = 0 ORDER BY it.source = 'manual', {_NEWEST}", (name,))]


def affected(conn: sqlite3.Connection, names: list[str], folder: Folder = "") -> dict[str, int]:
    """How many photos have any of these tags, on how many of them one is set or confirmed by the user,
    and how many are outside the open folders."""
    here, params = in_folder(folder)
    return dict(conn.execute(
        "SELECT COUNT(DISTINCT it.image_id) AS photos, COUNT(DISTINCT CASE it.source WHEN 'manual' THEN it.image_id END) AS manual, "
        f"COUNT(DISTINCT CASE WHEN i.missing = 0 AND NOT {here} THEN i.id END) AS away "
        "FROM image_tags it JOIN tags t ON t.id = it.tag_id JOIN images i ON i.id = it.image_id "
        "WHERE t.name IN (SELECT value FROM json_each(?))", [*params, json.dumps(names)]).fetchone())


def tag_counts(conn: sqlite3.Connection, folder: Folder = "", kind: str = "") -> list[dict]:
    here, params = _shown(folder, kind)
    rows = conn.execute(
        "SELECT t.name, COUNT(*) AS n, SUM(it.source != 'manual') AS auto FROM tags t "
        "JOIN image_tags it ON it.tag_id = t.id "
        f"JOIN images i ON i.id = it.image_id AND i.missing = 0 AND {here} "
        "GROUP BY t.id ORDER BY n DESC, t.name",
        params,
    ).fetchall()
    return [{"name": r["name"], "count": r["n"], "auto": r["auto"]} for r in rows]


def tags_for(conn: sqlite3.Connection, image_ids: list[int]) -> dict[int, dict]:
    """{image_id: {"tags": all tag names, "auto": the unconfirmed automatic ones,
    "info": {auto tag: {"source", "score", "note", "sure"}}, "confirmed": automatic tags you confirmed}}"""
    out = {i: {"tags": [], "auto": [], "info": {}, "confirmed": []} for i in image_ids}
    if not image_ids:
        return out
    marks = ",".join("?" * len(image_ids))
    for r in conn.execute(
        f"SELECT it.image_id, t.name, it.source, it.score, it.note, it.was, {_IS_SURE} FROM image_tags it JOIN tags t ON t.id = it.tag_id "
        f"WHERE it.image_id IN ({marks}) ORDER BY it.source = 'manual' DESC, t.name",
        image_ids,
    ):
        out[r[0]]["tags"].append(r[1])
        if r[2] != "manual":
            out[r[0]]["auto"].append(r[1])
            out[r[0]]["info"][r[1]] = {"source": r[2], "score": r[3], "note": stored(r[4]), "sure": bool(r[6])}
        elif r[5]:
            out[r[0]]["confirmed"].append(r[1])
    return out


# ---------------------------------------------------------------- search

FIELDS = {"таг": "таг", "папка": "папка", "година": "година", "tag": "таг", "folder": "папка", "year": "година"}  # both languages, always
_TERM = re.compile(rf'(-?)(?:({"|".join(FIELDS)}):)?(?:"([^"]+)"|([^\s,]+))', re.I)


def parse_query(q: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return (include, exclude), each a list of (field, term). The field is '' for a plain term.
    The fields are таг, папка and година, also when they were written as tag, folder and year.
    Supports "quoted phrases", -negation and a field with a colon before a term."""
    include, exclude = [], []
    for m in _TERM.finditer(q):
        term = normalize_tag(m.group(3) or m.group(4) or "")
        if not term or term == "-":
            continue
        (exclude if m.group(1) else include).append((FIELDS.get((m.group(2) or "").lower(), ""), term))
    return include, exclude


def _stem(term: str) -> str:
    for end in _BG_ENDINGS:
        if term.endswith(end) and len(term) - len(end) >= 3:
            return term[: -len(end)]
    return term


# what may follow the stem of a searched word: "вилата" also finds "вили" and "вилите", but not "вилица"
_WORD_ENDINGS = "|".join((*_BG_ENDINGS, "овете", "ове", "ият", "ия", "s"))
_LETTER = r"[^\W\d_]"
_LONG = 6  # letters of a stem that is hardly ever a part of an unrelated word


def _search_stem(term: str) -> tuple[str, bool]:
    """(stem, whether к and ц change places in it: "данък", "данъци")"""
    stem = term
    for end in ("овете", "ове", "s", *_BG_ENDINGS):
        if term.endswith(end) and len(term) - len(end) >= 3:
            stem = term[: -len(end)]
            break
    # not "улици" and "улика"
    soft = len(stem) >= 4 and (stem.endswith("к") or stem.endswith("ц") and term.endswith(("и", "ите")))
    return stem, soft and (stem[-2] != "и" or stem[-3] == "н")


def term_pattern(term: str, letter: str = _LETTER) -> str:
    """A regular expression for a searched term: at the start of a word, tolerant to Bulgarian endings.

    "бойл" -> "бойлер", "вилата" -> "вила", "къща" -> "стара къща", "ток" -> "токът" but not "поток".
    A term that begins with a digit or a sign is found anywhere, as in file names. A long one is too:
    "снабдяване" -> "водоснабдяване".
    letter: how the reader of the expression writes "any letter"; the page needs its own."""
    def literal(text: str) -> str:
        return r"\s+".join(re.sub(r"[\^$\\.*+?()\[\]{}|/]", r"\\\g<0>", part) for part in text.split())

    if not re.match(_LETTER, term):
        return literal(term)
    stem, soft = _search_stem(term)
    forms = [literal(term), f"{literal(stem)}(?:{_WORD_ENDINGS})?(?!{letter})"]
    if soft:
        other = f"к(?:{_WORD_ENDINGS})?" if stem[-1] == "ц" else "ци(?:те)?"
        forms.append(f"{literal(stem[:-1])}{other}(?!{letter})")
    start = "" if len(stem) >= _LONG else f"(?<!{letter})"
    return f"{start}(?:{'|'.join(forms)})"


def sure_part(term: str) -> str:
    """What every form of a searched term has. A plain search for it is fast and leaves few texts for the expression."""
    stem, soft = _search_stem(term)
    return (stem[:-1] if soft else stem).split()[0] if re.match(_LETTER, term) else term.split()[0]


def term_matches_tag(term: str, tag: str) -> bool:
    return re.search(term_pattern(term), tag) is not None


def split_query(q: str) -> tuple[str, str]:
    """(what is described in plain words, the filters: phrases, -words and таг:, папка:, година: or their English names). The description is what
    is left of the text as it was written, because in "3 268,00" the comma says something."""
    description, filters, end = "", [], 0
    for m in _TERM.finditer(q):
        if m[1] or m[2] or m[3]:
            description, end = f"{description}{q[end:m.start()]} ", m.end()
            filters.append(m[0])
    return " ".join((description + q[end:]).split()), " ".join(filters)


def _conditions(conn: sqlite3.Connection, q: str, untagged: bool = False, review: bool = False, check_text: bool = False,
                folder: Folder = "", kind: str = "", suggest: str = "", chance: str = "") -> tuple[list[str], list]:
    """SQL for the photos (`i`) that a search and the chosen view leave, and its parameters."""
    include, exclude = parse_query(q)
    all_tags = conn.execute("SELECT id, name FROM tags").fetchall()

    here, params = _shown(folder, kind)
    where = ["i.missing = 0", here]

    paths: list[tuple[int, str]] = []

    def term_clause(field: str, term: str) -> str:
        if field == "година":
            params.append(term)
            return "substr(COALESCE(i.taken, datetime(i.mtime, 'unixepoch')), 1, 4) = ?"
        found = re.compile(term_pattern(term)).search
        clauses = []
        if field != "папка":
            ids = [str(r["id"]) for r in all_tags if found(r["name"])]
            if ids:
                clauses.append(f"i.id IN (SELECT image_id FROM image_tags WHERE tag_id IN ({','.join(ids)}))")
        if field != "таг":
            part = sure_part(term)
            if not paths:
                paths.extend((r[0], r[1].lower()) for r in conn.execute(f"SELECT i.id, i.path FROM images i WHERE i.missing = 0 AND {here}", _shown(folder, kind)[1]))
            hits = [i for i, path in paths if part in path and found(os.path.dirname(path) if field else path)]
            if not field:  # the text read from the photo (OCR)
                hits += [r[0] for r in conn.execute("SELECT image_id, norm FROM ocr WHERE instr(norm, ?)", (part,)) if found(r[1])]
            if hits:
                clauses.append("i.id IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(hits))
        return f"({' OR '.join(clauses) or '0'})"

    for field, term in include:
        where.append(term_clause(field, term))
    for field, term in exclude:
        where.append("NOT " + term_clause(field, term))
    if untagged:
        where.append("i.id NOT IN (SELECT image_id FROM image_tags)")
    if review:
        where.append(f"i.id IN (SELECT image_id FROM image_tags WHERE source != 'manual' {CHANCES[chance]})")
    if suggest:
        where.append("i.id IN (SELECT it.image_id FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE t.name = ? AND it.source != 'manual')")
        params.append(suggest)
    if check_text:
        where.append("i.id IN (SELECT image_id FROM ocr WHERE review = 1)")
    return where, params


def matching(conn: sqlite3.Connection, q: str = "", **view) -> set[int]:
    """The photos that a search would show, in no order. view: as for search()."""
    where, params = _conditions(conn, q, **view)
    return {r[0] for r in conn.execute(f"SELECT i.id FROM images i WHERE {' AND '.join(where)}", params)}


def search(
    conn: sqlite3.Connection,
    q: str = "",
    untagged: bool = False,
    review: bool = False,
    check_text: bool = False,
    duplicates: bool = False,
    sort: str = "newest",
    offset: int = 0,
    limit: int = 200,
    folder: Folder = "",
    kind: str = "",
    suggest: str = "",
    chance: str = "",
    among: list[int] | None = None,
) -> dict:
    """duplicates: only the files that are there more than once, the copies of one next to each other.
    suggest: only the photos for which this tag is suggested and not answered yet.
    chance: with review, only the photos with a "sure" suggestion, or with one to "check"; a photo may have both.
    among: only these photos, in this order."""
    include, exclude = parse_query(q)
    where, params = _conditions(conn, q, untagged, review, check_text, folder, kind, suggest, chance)
    date = "COALESCE(i.taken, datetime(i.mtime, 'unixepoch'))"
    order, first = {
        "newest": (f"{date} DESC, i.path", f"MAX({date}) OVER same DESC"),
        "oldest": (f"{date} ASC, i.path", f"MIN({date}) OVER same"),
        "name": ("i.name COLLATE NOCASE, i.path", "MIN(LOWER(i.name)) OVER same"),
    }.get(sort, ("i.path", "MIN(i.path) OVER same"))
    if duplicates:  # the copies stand where the first one of them would
        where.append("d.id IS NOT NULL")
        order = f"{first.replace('same', '(PARTITION BY d.hash)')}, d.hash, {order}"
    images, first_params = "images i", []
    if among is not None:  # CROSS: the list is gone through once, and not again for every photo
        images, first_params, order = "json_each(?) f CROSS JOIN images i ON i.id = f.value", [json.dumps(among)], "f.key"

    copies, copies_params = _copies(folder)
    source = f"FROM {images} LEFT JOIN ({copies}) d ON d.id = i.id WHERE {' AND '.join(where)}"
    params = [*first_params, *copies_params, *params]
    total = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
    rows = conn.execute(f"SELECT {_ITEM} {source} ORDER BY {order} LIMIT ? OFFSET ?",
                        [*params, int(limit), int(offset)]).fetchall()
    shown = lambda terms: [f"{field}:{term}" if field else term for field, term in terms]
    return {"total": total, "items": _items(conn, rows), "include": shown(include), "exclude": shown(exclude), "marks": marks(include)}


def marks(include: list[tuple[str, str]]) -> list[str]:
    """What the page marks in the text of a photo; \\p{L} is JavaScript for any letter."""
    return [term_pattern(term, r"\p{L}") for field, term in include if not field and len(term) > 1]


_ITEM = "i.id, i.path, i.name, i.width, i.height, i.taken, i.rotation, i.mtime, i.kind, i.kind_by, d.n AS copies"


def _items(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict]:
    """Photos as the page gets them. `copies`: how many files have the same content, with this one; 0 when it is the only one."""
    tag_map = tags_for(conn, [r["id"] for r in rows])
    return [
        {
            "id": r["id"],
            "path": r["path"],
            "name": r["name"],
            "width": r["width"],
            "height": r["height"],
            "taken": r["taken"],
            "tags": tag_map[r["id"]]["tags"],
            "auto": tag_map[r["id"]]["auto"],
            "info": tag_map[r["id"]]["info"],
            "confirmed": tag_map[r["id"]]["confirmed"],
            "rotation": r["rotation"],
            "kind": r["kind"],
            "kind_by": r["kind_by"],
            "v": int(r["mtime"]),
            "copies": r["copies"] or 0,
        }
        for r in rows
    ]


def _copies(folder: Folder) -> tuple[str, list[str]]:
    """SQL for the files in these folders that have a copy there: id, hash of the content, n of all with it.
    A file that changed after it was read is not among them until it is read again."""
    here, params = in_folder(folder)
    return ("SELECT id, hash, n FROM (SELECT i.id, c.hash, COUNT(*) OVER (PARTITION BY c.hash) AS n FROM content c "
            "JOIN images i ON i.id = c.image_id AND i.size = c.size AND i.mtime = c.mtime "
            f"WHERE i.missing = 0 AND {here}) WHERE n > 1"), params


def copies_of(conn: sqlite3.Connection, image_id: int, folder: Folder = "") -> list[dict]:
    """The other files with the same content in these folders."""
    copies, params = _copies(folder)
    return _items(conn, conn.execute(
        f"SELECT {_ITEM} FROM images i JOIN ({copies}) d ON d.id = i.id "
        f"WHERE d.hash = (SELECT hash FROM ({copies}) WHERE id = ?) AND i.id != ? ORDER BY i.path",
        [*params, *params, image_id, image_id]).fetchall())


def view_counts(conn: sqlite3.Connection, folder: Folder = "", kind: str = "") -> dict[str, int]:
    """How many photos each view of the gallery holds, without a search."""
    here, params = _shown(folder, kind)
    copies, copies_params = _copies(folder)
    return dict(conn.execute(
        "SELECT COUNT(*) AS 'all', "
        "COALESCE(SUM(i.id NOT IN (SELECT image_id FROM image_tags)), 0) AS untagged, "
        "COALESCE(SUM(i.id IN (SELECT image_id FROM image_tags WHERE source != 'manual')), 0) AS review, "
        f"COALESCE(SUM(i.id IN (SELECT image_id FROM image_tags WHERE source != 'manual' {CHANCES['sure']})), 0) AS sure, "
        f"COALESCE(SUM(i.id IN (SELECT image_id FROM image_tags WHERE source != 'manual' {CHANCES['check']})), 0) AS 'check', "
        "COALESCE(SUM(i.id IN (SELECT image_id FROM ocr WHERE review = 1)), 0) AS check_text, "
        f"COALESCE(SUM(i.id IN (SELECT id FROM ({copies}))), 0) AS duplicates "
        f"FROM images i WHERE i.missing = 0 AND {here}",
        [*copies_params, *params],
    ).fetchone())


def rotate(conn: sqlite3.Connection, image_ids: list[int], degrees: int) -> dict[int, int]:
    """Turn photos by 90° steps (clockwise positive). Only the view changes, never
    the file. The photos are recognised again, text included if it was read."""
    ids = [int(i) for i in image_ids]
    marks = ",".join("?" * len(ids))
    with conn:
        conn.execute(f"UPDATE images SET rotation = ((rotation + ?) % 360 + 360) % 360 WHERE id IN ({marks})",
                     [int(degrees) // 90 * 90, *ids])
        look_again(conn, ids)
    return rotations(conn, ids)


def look_again(conn: sqlite3.Connection, ids: list[int]) -> None:
    """What was recognised in these photos was for another rotation."""
    marks = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM embeddings WHERE image_id IN ({marks})", ids)
    conn.execute(f"INSERT OR IGNORE INTO ocr_requests(image_id) SELECT image_id FROM ocr WHERE image_id IN ({marks})", ids)


def rotations(conn: sqlite3.Connection, ids: list[int]) -> dict[int, int]:
    return {r[0]: r[1] for r in conn.execute(f"SELECT id, rotation FROM images WHERE id IN ({','.join('?' * len(ids))})", ids)}


def turn(im: Image.Image, rotation: int) -> Image.Image:
    """Apply the user's rotation to an already upright (EXIF-transposed) image."""
    return im.rotate(-rotation, expand=True) if rotation % 360 else im


def get_image(conn: sqlite3.Connection, image_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM images WHERE id = ? AND missing = 0", (image_id,)).fetchone()


# ---------------------------------------------------------------- scanning

def roots(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT id, path FROM roots ORDER BY path"):
        here, params = in_folder(r["path"])
        n = conn.execute(f"SELECT COUNT(*) FROM images i WHERE i.missing = 0 AND {here}", params).fetchone()[0]
        out.append({"id": r["id"], "path": r["path"], "count": n, "exists": os.path.isdir(r["path"])})
    return out


Folder = str | Sequence[str]  # which photos: one folder, any of several, or "" for all that are known


def in_folder(folder: Folder) -> tuple[str, list[str]]:
    """SQL condition for the photos (`i`) in a folder and its subfolders, or in any of
    several. "" is every folder, but an empty list is none.

    All paths that begin with "/a/b/" sort between "/a/b/" and "/a/b0", because 0
    is the character after the slash. Unlike LIKE, this tells "Pics" from "pics"."""
    if not isinstance(folder, str):
        each = [in_folder(f) for f in folder if f]
        return f"({' OR '.join(sql for sql, _ in each) or '0'})", [p for _, params in each for p in params]
    if not folder:
        return "1", []
    root = folder.rstrip(os.sep)
    return "(i.path >= ? AND i.path < ?)", [root + os.sep, root + chr(ord(os.sep) + 1)]


def _shown(folder: Folder, kind: str) -> tuple[str, list[str]]:
    """The photos of one or more folders, and of one kind when it is given."""
    here, params = in_folder(folder)
    return (f"{here} AND i.kind = ?", [*params, kind]) if kind else (here, params)


def is_under(path: str, root: str) -> bool:
    return path.startswith(root.rstrip(os.sep) + os.sep)


def add_root(conn: sqlite3.Connection, path: str) -> str:
    real = str(Path(path).expanduser().resolve())
    if not os.path.isdir(real):
        raise ValueError(tr("Папката не съществува: {path}", path=real))
    with conn:
        conn.execute("INSERT OR IGNORE INTO roots(path) VALUES (?)", (real,))
    return real


def remove_root(conn: sqlite3.Connection, path: str) -> None:
    """Forget a folder. Its images are hidden but their tags are kept. Photos that
    another known folder also holds stay visible there."""
    here, params = in_folder(path)
    with conn:
        conn.execute("DELETE FROM roots WHERE path = ?", (path,))
        if path in (last := last_folders(conn)):
            _keep_last(conn, [p for p in last if p != path])
        for r in conn.execute("SELECT path FROM roots").fetchall():
            if is_under(path, r["path"]):
                return
            if is_under(r["path"], path):
                other, more = in_folder(r["path"])
                here += f" AND NOT {other}"
                params += more
        conn.execute(f"UPDATE images AS i SET missing = 1 WHERE {here}", params)


_NAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)([-_.]?)(\d\d)\2(\d\d)"
                        r"(?:(?:[-_. T]| at )?(\d\d)[-_.:]?(\d\d)[-_.:]?(\d\d)\d{0,3})?(?!\d)")


def date_from_name(name: str) -> str | None:
    """IMG_20230615_123456.jpg -> "2023-06-15 12:34:56". Cameras and phones write the date
    in the name, and it survives a copy that changes the date of the file."""
    for m in _NAME_DATE.finditer(name):
        day, clock = (m[1], m[3], m[4]), (m[5] or 0, m[6] or 0, m[7] or 0)
        for time in (clock, (0, 0, 0)):
            try:
                d = datetime(*map(int, day), *map(int, time))
            except ValueError:
                continue
            if 1990 <= d.year <= datetime.now().year:
                return d.isoformat(" ")
    return None


def _read_meta(path: str) -> tuple[int | None, int | None, str | None]:
    try:
        with Image.open(path) as im:
            width, height = im.size
            taken = None
            try:
                exif = im.getexif()
                raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)  # DateTimeOriginal / DateTime
                if raw:
                    taken = datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").isoformat(" ")
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            if (exif_orient := im.getexif().get(0x0112)) in (5, 6, 7, 8):
                width, height = height, width
            return width, height, taken or date_from_name(os.path.basename(path))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return None, None, None


class ScanStopped(Exception):
    """The user gave up waiting. What was found so far is kept."""


def check_folder(path: str) -> None:
    """Raises ValueError, in words for the user, when the folder cannot be read."""
    if not os.path.isdir(path):
        raise ValueError(tr("Папката не съществува: {path}", path=path))
    try:
        with os.scandir(path):
            pass
    except OSError:
        raise ValueError(tr("Няма достъп до папката: {path}", path=path)) from None


def _photo_files(root: str, skipped: dict[str, int] | None = None):
    """(folder, names of the photos in it) for every folder that is not hidden."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        names = []
        for f in sorted(filenames):
            ext = os.path.splitext(f)[1].lower()
            if f.startswith("."):
                continue
            if ext in IMAGE_EXTS:
                names.append(f)
            elif skipped is not None and ext in OTHER_EXTS:
                skipped[OTHER_EXTS[ext]] = skipped.get(OTHER_EXTS[ext], 0) + 1
        yield dirpath, names


def count_files(root: str, stop: threading.Event | None = None) -> int:
    """How many photo files there are, by name only, so that a scan can show how far it is."""
    n = 0
    for _, names in _photo_files(root):
        if stop is not None and stop.is_set():
            raise ScanStopped
        n += len(names)
    return n


def scan_root(conn: sqlite3.Connection, root: str, progress=None, every: int = 500,
              stop: threading.Event | None = None, keep: Sequence[str] = ()) -> dict:
    """Index images under root. Unchanged files are skipped.

    Files that disappeared are marked missing (tags kept). A new file with the
    same name and size as a missing one is treated as moved and keeps its tags.
    So is one with another name but the same size, date and dimensions: a rename
    changes none of them. `skipped` in the result counts the files that are not shown.
    When the missing one is in a folder that is not there now (a disk that is not
    connected), nobody knows if it was moved. Then the new photo gets a copy of
    the tags and the old one keeps its own.
    keep: folders inside this one whose photos are never marked missing here.
    """
    check_folder(root)
    offline = [r["path"] for r in conn.execute("SELECT path FROM roots") if not os.path.isdir(r["path"])]
    stats = {"added": 0, "updated": 0, "moved": 0, "missing": 0, "seen": 0, "skipped": {}}
    seen: set[str] = set()
    relinked: set[int] = set()
    here, params = in_folder(root)
    known = {
        r["path"]: r
        for r in conn.execute(
            f"SELECT i.id, i.path, i.size, i.mtime, i.missing FROM images i WHERE {here}",
            params,
        )
    }
    for dirpath, names in _photo_files(root, stats["skipped"]):
        for fn in names:
            if stop is not None and stop.is_set():
                conn.commit()
                raise ScanStopped
            path = os.path.join(dirpath, fn)
            try:
                st = os.stat(path)
            except OSError:
                continue
            seen.add(path)
            stats["seen"] += 1
            if stats["seen"] % every == 0:
                conn.commit()  # other requests can write between the parts of a big folder
                if progress:
                    progress(stats["seen"])
            old = known.get(path)
            if old and old["size"] == st.st_size and old["mtime"] == st.st_mtime:
                if old["missing"]:
                    conn.execute("UPDATE images SET missing = 0 WHERE id = ?", (old["id"],))
                continue
            w, h, taken = _read_meta(path)
            if w is None:
                stats["skipped"][BROKEN] = stats["skipped"].get(BROKEN, 0) + 1
                continue
            if old:
                conn.execute(
                    "UPDATE images SET size=?, mtime=?, width=?, height=?, taken=?, missing=0 WHERE id=?",
                    (st.st_size, st.st_mtime, w, h, taken, old["id"]),
                )
                stats["updated"] += 1
                continue
            gone = [r for r in conn.execute("SELECT id, path, name, mtime, width, height, missing FROM images WHERE size = ?", (st.st_size,))
                    if r["id"] not in relinked and not os.path.exists(r["path"])]
            moved = next((r for r in gone if r["name"] == fn), None)
            if moved is None:
                renamed = [r for r in gone if (r["mtime"], r["width"], r["height"]) == (st.st_mtime, w, h)]
                moved = renamed[0] if len(renamed) == 1 else None  # of two equal files nobody knows which one it was
            if moved and not any(is_under(moved["path"], r) for r in offline):
                relinked.add(moved["id"])
                conn.execute(
                    "UPDATE images SET path=?, name=?, mtime=?, width=?, height=?, taken=?, missing=0 WHERE id=?",
                    (path, fn, st.st_mtime, w, h, taken, moved["id"]),
                )
                _copy_text(conn, moved["path"], path)
                stats["moved"] += 1
            else:
                new_id = conn.execute(
                    "INSERT INTO images(path, name, size, mtime, width, height, taken) VALUES (?,?,?,?,?,?,?)",
                    (path, fn, st.st_size, st.st_mtime, w, h, taken),
                ).lastrowid
                if moved:
                    _copy_tags(conn, moved["id"], new_id)
                    _copy_text(conn, moved["path"], path)
                stats["added"] += 1
        conn.commit()
    gone = [
        r["id"]
        for p, r in known.items()
        if p not in seen and not r["missing"] and r["id"] not in relinked and not any(is_under(p, k) for k in keep)
    ]
    conn.executemany("UPDATE images SET missing = 1 WHERE id = ?", [(i,) for i in gone])
    stats["missing"] = len(gone)
    conn.commit()
    return stats


def _copy_tags(conn: sqlite3.Connection, old: int, new: int) -> None:
    conn.execute("INSERT INTO image_tags(image_id, tag_id, source, score, note, was) "
                 "SELECT ?, tag_id, source, score, note, was FROM image_tags WHERE image_id = ?", (new, old))
    conn.execute("INSERT INTO rejected(image_id, tag_id) SELECT ?, tag_id FROM rejected WHERE image_id = ?", (new, old))
    conn.execute("UPDATE images SET (rotation, kind, kind_by) = (SELECT rotation, kind, kind_by FROM images WHERE id = ?) "
                 "WHERE id = ?", (old, new))


def _copy_text(conn: sqlite3.Connection, old: str, new: str) -> None:
    """The .md text is found by the path of the photo, so a moved photo needs it in the new place too."""
    from .ocr import text_file, texts_root

    root = texts_root(conn)
    was, now = text_file(root, old), text_file(root, new)
    if was.is_file() and not now.exists():
        now.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(was, now)


def _add_stats(total: dict, stats: dict) -> None:
    for why, n in stats["skipped"].items():
        total["skipped"][why] = total["skipped"].get(why, 0) + n
    for k, v in stats.items():
        if k != "skipped":
            total[k] += v


def scan_all(conn: sqlite3.Connection, progress=None) -> dict:
    total = {"added": 0, "updated": 0, "moved": 0, "missing": 0, "seen": 0, "skipped": {}}
    for r in roots(conn):
        try:
            _add_stats(total, scan_root(conn, r["path"], progress))
        except ValueError:  # the folder is not there now; its photos stay as they are
            continue
    return total


def outermost(folders: Sequence[str]) -> list[str]:
    """The folders to scan for all of these: without the ones that the scan of another one goes through.
    It does not go into hidden folders."""
    def covers(outer: str, inner: str) -> bool:
        return is_under(inner, outer) and not any(part.startswith(".") for part in Path(inner).relative_to(outer).parts)

    return sorted(f for f in set(folders) if not any(covers(other, f) for other in folders))


def scan_folders(conn: sqlite3.Connection, folders: Sequence[str], progress=None, every: int = 500,
                 stop: threading.Event | None = None, away: Sequence[str] = ()) -> dict:
    """Scan several folders, which may be inside each other, and go through every file once.
    away: folders that cannot be read now. Their photos stay as they are."""
    total = {"added": 0, "updated": 0, "moved": 0, "missing": 0, "seen": 0, "skipped": {}}
    todo = outermost(folders)
    for f in todo:
        before = total["seen"]
        keep = [k for k in (*away, *todo) if is_under(k, f)]
        _add_stats(total, scan_root(conn, f, progress and (lambda n: progress(before + n)), every, stop, keep))
    return total
