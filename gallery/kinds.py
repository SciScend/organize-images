"""Is an image a photo, a document or something else?

The kind follows the content, not where the image comes from. A document is almost
only text, printed or by hand. Cards, posters, maps, drawings and screens with
buttons or a short message are "other". A photo shows people, places and things.

The model compares every image with descriptions of the three kinds, and the best
match of each kind is its score. Where the scores are close, the number of
characters read from the image decides. A kind chosen by the user is never changed.

images.kind_by: '' not decided yet, 'auto' by this file, 'manual' by the user.
"""

from __future__ import annotations

import sqlite3

import numpy as np

from . import db, reader
from .lang import tr

KINDS = ("photo", "document", "other")

DOCUMENTS = ["a photo of a document", "a photo of a printed page with text", "a scanned document", "a photo of a paper letter",
             "a photo of a receipt or an invoice", "a photo of a handwritten note on paper",
             "a photo of a form with stamps and signatures", "a screenshot with a lot of text", "a printed timetable",
             "a screenshot of an article", "a screenshot of a long email", "a photo of a computer screen with an article"]
PHOTOS = ["a photo of people", "a photo of a landscape", "a photo of a room", "a photo of a building", "a photo of an object",
          "a photo of an animal", "a photo of food", "a photo of a car", "a photo of a street sign", "a photo of a product label",
          "a photo of plants", "a photo of a device", "a photo of a box", "a photo of a book cover",
          "a photo of clothes", "a photo of a baby", "a photo of a computer on a desk", "a photo of a machine with a display"]
OTHERS = ["a greeting card", "a Christmas card with an illustration", "a postcard", "a poster or a flyer",
          "a map", "a screenshot of a map", "a chart or a graph", "a diagram", "a technical drawing",
          "a screenshot of a settings screen", "a screenshot of an app with buttons", "a screenshot of a phone app",
          "a screenshot of an error message", "a photo of a computer screen with an error message"]

# Measured on a real library of 1581 images, with 44 examples given by the user. "Clear" are
# the images that lead by 3 and more: 168 documents and 58 others with their text read
LEAD = 2.0         # over a photo: enough for a document with little or no text, and for other
SURE = 3.0         # of other over a document, whatever the text; and of a photo over a document
SOME_TEXT = 100    # characters that make a document of an image the model is not sure about
MUCH_TEXT = 400    # and of one that looks like a photo, for example a screenshot
SCREEN_TEXT = 300  # fewer make other of an image between a document and other: true for 91% of
                   # the clear others and 15% of the clear documents
READS_MORE = {SOME_TEXT: 200, SCREEN_TEXT: 700}  # PP-OCR also reads the small print and the signs in a photo: with these
                   # limits it is wrong for 21 of the 207 images that depend on them, and with the ones above for 52


def looks(model, X: np.ndarray) -> np.ndarray:
    """The scores of every image as (document, photo, other)."""
    return model.scale * np.stack([(X @ model.embed_texts(t).T).max(axis=1) for t in (DOCUMENTS, PHOTOS, OTHERS)], axis=1)


def _is_page(margin: float, text: int | None, some_text: int) -> bool:
    """A document rather than a photo. margin: how much better the documents match."""
    if margin >= LEAD:
        return True
    if margin > -SURE:
        return margin > 0 if text is None else text >= some_text
    return margin > -2 * SURE and (text or 0) >= MUCH_TEXT


def decide(look, text: int | None, by: str = "") -> str:
    """look: the scores (document, photo, other), None when the model has not seen the image.
    text: characters read, None when not read. by: who has read them. No text alone never rules out a document:
    of a page written by hand often nothing is read."""
    some_text, screen_text = (READS_MORE[n] if by == reader.NAME else n for n in (SOME_TEXT, SCREEN_TEXT))
    if look is None:
        return "document" if (text or 0) >= some_text else "photo"
    document, photo, other = look
    page = _is_page(document - photo, text, some_text)
    if other > max(document, photo):
        if not page:
            return "other" if other - photo >= LEAD else "photo"
        if other - document >= SURE or text is not None and text < screen_text:
            return "other"
    return "document" if page else "photo"


def classify(conn: sqlite3.Connection, model=None) -> int:
    """Decide the kind of all images that the user did not decide. Returns how many changed.

    Without a model an image it has already judged keeps its kind."""
    seen: dict[int, list[float]] = {}
    if model is not None:
        from .autotag import load_embeddings

        ids, X = load_embeddings(conn, model.name)
        if len(ids):
            seen = dict(zip(ids.tolist(), looks(model, X).tolist()))
    changes = []
    for i, kind, by, text, read_by, judged in conn.execute(
        "SELECT i.id, i.kind, i.kind_by, length(o.text), o.reader, EXISTS (SELECT 1 FROM embeddings e WHERE e.image_id = i.id AND length(e.vec) > 0) "
        "FROM images i LEFT JOIN ocr o ON o.image_id = i.id WHERE i.missing = 0 AND i.kind_by != 'manual'"
    ).fetchall():
        if model is None and judged and by:
            continue
        now = decide(seen.get(i), text, read_by)
        if (now, "auto") != (kind, by):
            changes.append((now, i, kind))
    with conn:
        # the user may have decided meanwhile
        conn.executemany("UPDATE images SET kind = ?, kind_by = 'auto' WHERE id = ? AND kind_by != 'manual'", [c[:2] for c in changes])
    return sum(now != old for now, _, old in changes)


def set_kind(conn: sqlite3.Connection, image_ids: list[int], kind: str) -> None:
    """'auto' gives the decision back to the program."""
    if kind != "auto" and kind not in KINDS:
        raise ValueError(tr("Видът е снимка, документ или друго"))
    with conn:
        if kind == "auto":
            conn.executemany("UPDATE images SET kind_by = '' WHERE id = ?", [(i,) for i in image_ids])
        else:
            conn.executemany("UPDATE images SET kind = ?, kind_by = 'manual' WHERE id = ?", [(kind, i) for i in image_ids])


def of(conn: sqlite3.Connection, image_ids: list[int]) -> dict[int, dict]:
    out = {}
    for i in range(0, len(image_ids), 5000):
        part = image_ids[i:i + 5000]
        for r in conn.execute(f"SELECT id, kind, kind_by FROM images WHERE id IN ({','.join('?' * len(part))})", part):
            out[r[0]] = {"kind": r[1], "kind_by": r[2]}
    return out


def counts(conn: sqlite3.Connection, folder: db.Folder = "") -> dict[str, int]:
    here, params = db.in_folder(folder)
    n = dict(conn.execute(f"SELECT i.kind, COUNT(*) FROM images i WHERE i.missing = 0 AND {here} GROUP BY i.kind", params).fetchall())
    return {"all": sum(n.values()), **{k: n.get(k, 0) for k in KINDS}}
