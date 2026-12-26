"""Is an image a photo or a document?

The model compares every image with descriptions of documents and of ordinary
photos. The difference of the two best matches is the margin. Far from zero it is
enough; close to zero the text read from the image decides. A kind chosen by the
user is never changed.

images.kind_by: '' not decided yet, 'auto' by this file, 'manual' by the user.
"""

from __future__ import annotations

import sqlite3

import numpy as np

from . import db

KINDS = ("photo", "document")

DOCUMENTS = ["a photo of a document", "a photo of a printed page with text", "a scanned document", "a photo of a paper letter",
             "a photo of a receipt or an invoice", "a photo of a handwritten note on paper",
             "a photo of a form with stamps and signatures", "a screenshot with a lot of text"]
PHOTOS = ["a photo of people", "a photo of a landscape", "a photo of a room", "a photo of a building", "a photo of an object",
          "a photo of an animal", "a photo of food", "a photo of a car", "a photo of a street sign", "a photo of a product label",
          "a photo of plants", "a photo of a device"]

# Measured on 21 generated documents (margin 4.4 and more) and 78 ordinary photos (0.6 and less),
# and on a real library, where few images are between -3 and 3
SURE = 3.0
SOME_TEXT = 100    # characters that make a document of an image the model is not sure about
MUCH_TEXT = 400    # and of one that looks like a photo, for example a screenshot


def margins(model, X: np.ndarray) -> np.ndarray:
    docs, photos = model.embed_texts(DOCUMENTS), model.embed_texts(PHOTOS)
    return model.scale * ((X @ docs.T).max(axis=1) - (X @ photos.T).max(axis=1))


def decide(margin: float | None, text: int | None) -> str:
    """margin: None when the model has not seen the image. text: characters read, None when not read."""
    if margin is None:
        return "document" if (text or 0) >= SOME_TEXT else "photo"
    if margin >= SURE:
        return "document"
    if margin > -SURE:
        return "document" if (margin > 0 if text is None else text >= SOME_TEXT) else "photo"
    return "document" if margin > -2 * SURE and (text or 0) >= MUCH_TEXT else "photo"


def classify(conn: sqlite3.Connection, model=None) -> int:
    """Decide the kind of all images that the user did not decide. Returns how many changed.

    Without a model an image it has already judged keeps its kind."""
    seen: dict[int, float] = {}
    if model is not None:
        from .autotag import load_embeddings

        ids, X = load_embeddings(conn, model.name)
        if len(ids):
            seen = dict(zip(ids.tolist(), margins(model, X).tolist()))
    changes = []
    for i, kind, by, text, judged in conn.execute(
        "SELECT i.id, i.kind, i.kind_by, length(o.text), EXISTS (SELECT 1 FROM embeddings e WHERE e.image_id = i.id AND length(e.vec) > 0) "
        "FROM images i LEFT JOIN ocr o ON o.image_id = i.id WHERE i.missing = 0 AND i.kind_by != 'manual'"
    ).fetchall():
        if model is None and judged and by:
            continue
        now = decide(seen.get(i), text)
        if (now, "auto") != (kind, by):
            changes.append((now, i, kind))
    with conn:
        # the user may have decided meanwhile
        conn.executemany("UPDATE images SET kind = ?, kind_by = 'auto' WHERE id = ? AND kind_by != 'manual'", [c[:2] for c in changes])
    return sum(now != old for now, _, old in changes)


def set_kind(conn: sqlite3.Connection, image_ids: list[int], kind: str) -> None:
    """'auto' gives the decision back to the program."""
    if kind != "auto" and kind not in KINDS:
        raise ValueError("Видът е снимка или документ")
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


def counts(conn: sqlite3.Connection, folder: str = "") -> dict[str, int]:
    here, params = db.in_folder(folder)
    n = dict(conn.execute(f"SELECT i.kind, COUNT(*) FROM images i WHERE i.missing = 0 AND {here} GROUP BY i.kind", params).fetchall())
    return {"all": sum(n.values()), "photo": n.get("photo", 0), "document": n.get("document", 0)}
