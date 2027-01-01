"""The two languages of the interface.

The Bulgarian text stands in the code where it is used, and is also the key: tr("Няма достъп до папката: {path}", path=...).
texts.py has the English next to it. The page does the same with static/lang.js.

A message is often made at one moment and read later, when the language may be another one (the status of the
background work, the name of an undo step). So tr() gives a Text: a normal string in Bulgarian, for the terminal
and the log, which remembers what it was made from. Only when it goes to the page or to the desktop does say() or
render() write it in the chosen language.

A text with a number has two forms, "{n} снимка|{n} снимки", the first one for 1.
"""

from __future__ import annotations

import functools
import html as html_lib
import json
import os
import re
import sqlite3
from pathlib import Path

from .texts import ENGLISH

DEFAULT = "bg"
LANGUAGES = ("bg", "en")
FILE = "language"  # next to the database, for the launcher script, which has to speak also when Python is gone

# what the program writes in the database as the reason for a suggestion (image_tags.note), always in Bulgarian
NOTES = (
    "разпознато от модела",
    "прилича на снимки, които сте тагнали така",
    "от името на папката",
    "от файла с текста",
    "по текста, избран от {by}",
    "в текста има {words}",
    "в заглавието има {words}",
    "текстът прилича на примерите ви, общи думи: {words}",
    "по името на файла",
    "по другите страници на документа",
    "на снимки от същите минути",
    "по смисъла на текста",
    "по вида",
    "прилича на документи с този таг",
)


class Text(str):
    """A message in Bulgarian that can be said in the other language too."""

    template: str
    values: dict

    def __new__(cls, template: str, values: dict):
        self = super().__new__(cls, _fill(template, values, DEFAULT))
        self.template, self.values = template, values
        return self

    def __reduce__(self):
        return Text, (self.template, self.values)


def _fill(template: str, values: dict, language: str) -> str:
    text = template if language == DEFAULT else ENGLISH.get(template, template)
    if "|" in text:
        text = text.split("|")[values["n"] != 1]
    # not str.format: a brace in the name of a file must do no harm
    text = re.sub(r"\{(\w+)\}", lambda m: say(values[m[1]], language) if m[1] in values else m[0], text)
    return text if language == DEFAULT or template not in NOTES else re.sub("\u201e([^\u201c]*)\u201c", r'"\1"', text)


def tr(template: str, **values) -> Text:
    """A text of texts.py. The form of a text with "|" is chosen by the value `n`."""
    return Text(template, values)


def joined(between: str, parts) -> Text:
    """Several messages in one."""
    parts = list(parts)
    return Text(between.join(f"{{p{i}}}" for i in range(len(parts))), {f"p{i}": p for i, p in enumerate(parts)})


def said(error: BaseException) -> str:
    """The message of an exception. str() would forget that it is a Text."""
    first = error.args[0] if len(error.args) == 1 else None
    return first if isinstance(first, Text) else str(error)


def say(value, language: str) -> str:
    return _fill(value.template, value.values, language) if isinstance(value, Text) else str(value)


def render(data, language: str):
    """The same data with every Text in it in this language."""
    if language == DEFAULT:
        return data
    if isinstance(data, Text):
        return say(data, language)
    if isinstance(data, dict):
        return {say(k, language) if isinstance(k, Text) else k: render(v, language) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [render(v, language) for v in data]
    return data


_STORED = [(note, re.compile(re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>.+)", re.escape(note)), re.S)) for note in NOTES]


@functools.lru_cache(maxsize=4096)
def stored(note: str | None) -> str | None:
    """A reason from the database. It is a Text when the program has written it."""
    for template, form in _STORED if note else ():
        if m := form.fullmatch(note):
            return Text(template, m.groupdict())
    return note


# ---------------------------------------------------------------- the choice

def chosen(db_path: str | os.PathLike) -> str:
    """The language of the interface. Asked every time: the choice is in the database, and also a window of the desktop
    must be in this language when the gallery itself cannot start."""
    try:
        conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = 'language'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return DEFAULT  # a new gallery
    return row[0] if row and row[0] in LANGUAGES else DEFAULT


def write_file(data: str | os.PathLike, language: str) -> None:
    """Tell the launcher script (desktop.py)."""
    path = Path(data) / FILE
    try:
        if language != (path.read_text("utf-8").strip() if path.is_file() else DEFAULT):
            path.write_text(language + "\n", "utf-8")
    except (OSError, ValueError):
        pass  # then it speaks as before


# ---------------------------------------------------------------- the HTML of the page

_CYRILLIC = "[\u0400-\u04ff]"
_IN_HTML = re.compile(rf'(?<=>)[^<>]*{_CYRILLIC}[^<>]*(?=<)|(?<==")[^"<>]*{_CYRILLIC}[^"<>]*(?=")')


def html_texts(html: str) -> list[str]:
    """Every Bulgarian text and attribute of a page."""
    return [m[0].strip() for m in _IN_HTML.finditer(html)]


def page(html: str, language: str) -> str:
    """A page in this language, with the texts that its scripts need."""
    if language == DEFAULT:
        return html

    def english(m: re.Match) -> str:
        text = m[0].strip()
        return m[0].replace(text, html_lib.escape(ENGLISH.get(text, text)))

    table = json.dumps(ENGLISH, ensure_ascii=False).replace("<", "\\u003c")
    html = _IN_HTML.sub(english, html).replace('<html lang="bg">', f'<html lang="{language}">')
    return html.replace("</head>", f'<script type="application/json" id="texts">{table}</script>\n</head>')
