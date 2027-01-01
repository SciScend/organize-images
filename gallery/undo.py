"""Taking back the last actions on tags, kinds and rotation.

Before an action the rows it can touch are remembered as they are. Taking it back
puts exactly these rows in place again, with the removed tags that the program
remembers. Only the newest action can be taken back, then the one before it, so
nothing newer is ever overwritten. The list lives as long as the program runs.
"""

from __future__ import annotations

import sqlite3
import threading

from . import db
from .lang import tr

DEPTH = 30
_PART = 5000  # ids in one query

_LINKS = ("SELECT x.image_id, t.name, x.source, x.score, x.note, x.was FROM image_tags x JOIN tags t ON t.id = x.tag_id WHERE ",
          "SELECT x.image_id, t.name FROM rejected x JOIN tags t ON t.id = x.tag_id WHERE ")


def _where(ids: list[int] | None, tags: list[str] | None):
    """SQL conditions for these tags on these photos; None is all of them."""
    by_tag = f"x.tag_id IN (SELECT id FROM tags WHERE name IN ({','.join('?' * len(tags))}))" if tags is not None else "1"
    if ids is None:
        yield by_tag, tags or []
        return
    for i in range(0, len(ids), _PART):
        part = ids[i:i + _PART]
        yield f"x.image_id IN ({','.join('?' * len(part))}) AND {by_tag}", [*part, *(tags or [])]


class Undo:
    def __init__(self):
        self._stack: list[dict] = []
        self._last = 0
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._stack.clear()

    def before_tags(self, conn: sqlite3.Connection, label: str, ids: list[int] | None, tags: list[str] | None) -> int:
        """Remember these tags on these photos. ids=None also remembers what a rename or
        a delete changes elsewhere: vocabulary, rules and names of folders."""
        step = {"label": label, "ids": ids, "tags": tags, "links": [], "rejected": [], "kinds": [], "turns": []}
        for where, params in _where(ids, tags):
            for sql, key in zip(_LINKS, ("links", "rejected")):
                step[key] += [tuple(r) for r in conn.execute(sql + where, params)]
        marks = ",".join("?" * len(tags or []))
        lifted = f" WHERE name IN ({marks})" if ids is not None and tags else ""
        step["alias"] = [tuple(r) for r in conn.execute("SELECT name, tag FROM tag_alias" + lifted, (tags or []) if lifted else [])]
        if ids is None:
            step["vocab"] = [tuple(r) for r in conn.execute(f"SELECT tag, prompt, enabled FROM vocab WHERE tag IN ({marks})", tags)]
            step["rules"] = [tuple(r) for r in conn.execute(f"SELECT id, words, tag FROM text_rules WHERE tag IN ({marks})", tags)]
        return self._push(step)

    def before_kinds(self, conn: sqlite3.Connection, label: str, ids: list[int]) -> int:
        rows = []
        for i in range(0, len(ids), _PART):
            part = ids[i:i + _PART]
            rows += [tuple(r) for r in conn.execute(
                f"SELECT kind, kind_by, id FROM images WHERE id IN ({','.join('?' * len(part))})", part)]
        return self._push({"label": label, "ids": ids, "tags": [], "links": [], "rejected": [], "alias": [], "kinds": rows, "turns": []})

    def before_turn(self, conn: sqlite3.Connection, label: str, ids: list[int]) -> int:
        rows = [(rotation, i) for i, rotation in db.rotations(conn, ids).items()]
        return self._push({"label": label, "ids": ids, "tags": [], "links": [], "rejected": [], "alias": [], "kinds": [], "turns": rows})

    def _push(self, step: dict) -> int:
        with self._lock:
            self._last += 1
            self._stack.append({**step, "id": self._last})
            del self._stack[:-DEPTH]
            return self._last

    def drop(self, step_id: int) -> None:
        """The action failed, so there is nothing to take back."""
        with self._lock:
            self._stack = [s for s in self._stack if s["id"] != step_id]

    def run(self, conn: sqlite3.Connection, step_id: int | None = None) -> dict:
        """Take back the newest action. With step_id, only if it is that one."""
        with self._lock:
            if not self._stack:
                raise ValueError(tr("Няма какво да се отмени"))
            step = self._stack[-1]
            if step_id is not None and step["id"] != step_id:
                raise ValueError(tr("Това вече не може да се отмени, защото след него има друго действие"))
            with conn:
                self._put_back(conn, step)
            self._stack.pop()
        ids = step["ids"] if step["ids"] is not None else sorted({r[0] for r in step["links"] + step["rejected"]})
        return {"label": step["label"], "ids": ids, "global": step["ids"] is None, "kinds": bool(step["kinds"]), "turned": bool(step["turns"])}

    @staticmethod
    def _put_back(conn: sqlite3.Connection, step: dict) -> None:
        ids, tags = step["ids"], step["tags"]
        if step["kinds"]:
            conn.executemany("UPDATE images SET kind = ?, kind_by = ? WHERE id = ?", step["kinds"])
            return
        if step["turns"]:
            conn.executemany("UPDATE images SET rotation = ? WHERE id = ?", step["turns"])
            db.look_again(conn, ids)
            return
        for where, params in _where(ids, tags):
            conn.execute(f"DELETE FROM image_tags AS x WHERE {where}", params)
            conn.execute(f"DELETE FROM rejected AS x WHERE {where}", params)
        tag_id = {n: db._tag_id(conn, n) for n in {r[1] for r in step["links"] + step["rejected"]}}
        conn.executemany("INSERT INTO image_tags(image_id, tag_id, source, score, note, was) VALUES (?, ?, ?, ?, ?, ?)",
                         [(r[0], tag_id[r[1]], *r[2:]) for r in step["links"]])
        conn.executemany("INSERT INTO rejected(image_id, tag_id) VALUES (?, ?)", [(r[0], tag_id[r[1]]) for r in step["rejected"]])
        if ids is None:
            marks = ",".join("?" * len(tags))
            conn.execute("DELETE FROM tag_alias")
            conn.execute(f"DELETE FROM vocab WHERE tag IN ({marks})", tags)
            conn.executemany("INSERT INTO vocab(tag, prompt, enabled) VALUES (?, ?, ?)", step["vocab"])
            conn.execute(f"DELETE FROM text_rules WHERE tag IN ({marks})", tags)
            # a rule added since then may have taken the number
            conn.executemany("INSERT INTO text_rules(id, words, tag) VALUES ((SELECT ?1 WHERE NOT EXISTS (SELECT 1 FROM text_rules WHERE id = ?1)), ?2, ?3)", step["rules"])
        conn.executemany("INSERT OR REPLACE INTO tag_alias(name, tag) VALUES (?, ?)", step["alias"])
