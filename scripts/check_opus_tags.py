"""Compare a folder of .md texts with its backup after a model has added tags to them.

    uv run python scripts/check_opus_tags.py --texts data/texts --backup data/backups/<copy>/texts \\
        --progress data/doc-tags/progress.json --db data/gallery.db --old-db data/backups/<copy>/gallery.db

It only reads. The exit code is 0 when all of this is true:

- every text in the backup is still there, and every one of them is in the progress file;
- every document in the progress file is done, or skipped with a reason, and a done one has its .md file
  with `tags_by`, or with `not_a_document: true` and no tags;
- texts with `edited: true` are the same to the last byte below the front matter, and no line of the
  front matter is lost; so are the texts that only had to get tags (group "ready");
- no document has more than 4 tags from the model;
- with --db and --old-db: the tags put by hand and the rejected tags are the same in both, and every image marked as
  a document is in the progress file.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gallery.db import split_tags  # noqa: E402
from gallery.ocr import parse_md, text_file  # noqa: E402

MOST = 4
_FRONT = re.compile(rb"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


def parts(raw: bytes) -> tuple[list[bytes], bytes]:
    """Lines of the front matter, and everything below it byte for byte."""
    m = _FRONT.match(raw)
    return (m[1].splitlines(), raw[m.end():]) if m else ([], raw)


def check(texts: Path, backup: Path, progress: dict) -> tuple[list[str], Counter]:
    """(problems, how many documents in each state)"""
    bad, counts = [], Counter()
    documents = progress["documents"]
    for old in sorted(backup.rglob("*.md")):
        name = old.relative_to(backup).as_posix()
        now = texts / name
        if name not in documents:
            bad.append(f"not in the progress file: {name}")
        if not now.is_file():
            bad.append(f"the text is gone: {name}")
            continue
        (front, body), (front_now, body_now) = parts(old.read_bytes()), parts(now.read_bytes())
        edited = parse_md(old.read_text("utf-8"))[0].get("edited", "").lower() == "true"
        counts["edited by hand"] += edited
        if edited or documents.get(name, {}).get("group") == "ready":
            if body != body_now:
                bad.append(f"the text has changed: {name}")
            if lost := [x for x in front if x not in front_now and not x.startswith((b"tags:", b"tags_by:"))]:
                bad.append(f"{len(lost)} lines of the front matter have changed: {name}")
    for name, d in documents.items():
        counts[f"{d['group']}: {d['state']}"] += 1
        if d["state"] == "skipped":
            if not d.get("reason"):
                bad.append(f"skipped without a reason: {name}")
        elif d["state"] != "done":
            bad.append(f"not done: {name}")
        elif not (texts / name).is_file():
            bad.append(f"done, but there is no .md file: {name}")
        else:
            meta = parse_md((texts / name).read_text("utf-8"))[0]
            if meta.get("not_a_document") == "true":
                if meta.get("tags"):
                    bad.append(f"not a document, but it has tags: {name}")
            elif not meta.get("tags_by"):
                bad.append(f"done, but without tags_by: {name}")
    for f in texts.rglob("*.md"):
        if len(split_tags(parse_md(f.read_text("utf-8"))[0].get("tags", ""))) > MOST:
            bad.append(f"more than {MOST} tags: {f.relative_to(texts).as_posix()}")
    return bad, counts


def by_hand(database: Path) -> tuple[set, set, set]:
    """(tags put by hand, rejected tags, paths of the documents), by path and name: ids may differ"""
    conn = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    try:
        manual = conn.execute("SELECT i.path, t.name FROM image_tags it JOIN images i ON i.id = it.image_id "
                              "JOIN tags t ON t.id = it.tag_id WHERE it.source = 'manual'")
        rejected = conn.execute("SELECT i.path, t.name FROM rejected r JOIN images i ON i.id = r.image_id JOIN tags t ON t.id = r.tag_id")
        documents = conn.execute("SELECT path FROM images WHERE kind = 'document' AND missing = 0")
        return set(manual), set(rejected), {path for path, in documents}
    finally:
        conn.close()


def check_database(now: Path, old: Path, progress: dict) -> list[str]:
    manual, rejected, documents = by_hand(now)
    manual_old, rejected_old, _ = by_hand(old)
    bad = [f"{what}: {len(a - b)} new, {len(b - a)} lost" for what, a, b in (
        ("the tags put by hand differ", manual, manual_old), ("the rejected tags differ", rejected, rejected_old)) if a != b]
    names = sorted(text_file(Path(), path).as_posix() for path in documents)
    return bad + [f"a document that is not in the progress file: {n}" for n in names if n not in progress["documents"]]


def main() -> int:
    p = argparse.ArgumentParser(description="Проверка на таговете от модел спрямо резервното копие")
    for name in ("texts", "backup", "progress"):
        p.add_argument(f"--{name}", type=Path, required=True)
    for name in ("db", "old-db"):
        p.add_argument(f"--{name}", type=Path)
    a = p.parse_args()
    if bool(a.db) != bool(a.old_db):
        p.error("--db и --old-db вървят заедно")
    progress = json.loads(a.progress.read_text("utf-8"))
    bad, counts = check(a.texts, a.backup, progress)
    if a.db:
        bad += check_database(a.db, a.old_db, progress)
    for k, n in sorted(counts.items()):
        print(f"{n:5}  {k}")
    print(*bad, sep="\n")
    print("OK" if not bad else f"{len(bad)} problems")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
