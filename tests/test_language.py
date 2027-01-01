"""The two languages: every text is in both, the choice is kept, and what the server says follows it."""

import ast
import io
import json
import re
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from test_start import ServerCase, ask

from gallery import autotag, backup, db, lang, ocr, window
from gallery.lang import NOTES, Text, joined, render, said, say, stored, tr
from gallery.server import STATIC, serve
from gallery.session import Session
from gallery.texts import ENGLISH

CYRILLIC = re.compile("[\u0400-\u04ff]")
CODE = Path(lang.__file__).parent
PAGES = ("index.html", "start.html")
OWN_NAME = "Български"  # a language is called by its own name


# ---------------------------------------------------------------- what the code uses

_KEY = r'''(?P<quote>["'])(?P<key>(?:\\.|(?!(?P=quote))[^\\\n])*)(?P=quote)'''
_TR_JS = re.compile(r"\btr\(" + _KEY)
_PLURAL_JS = re.compile(r"\bplural\((?:[^\"'`()]|\([^()]*\))*, " + _KEY)


def used_in_script(source: str) -> tuple[set[str], str]:
    """(the texts that tr() and plural() are given, the code without them and without comments)"""
    code, used = re.sub(r"/\*.*?\*/|(?:^|(?<=\s))//[^\n]*", "", source, flags=re.S), set()
    for call in (_TR_JS, _PLURAL_JS):
        used |= {re.sub(r"\\(.)", r"\1", m["key"]) for m in call.finditer(code)}
        code = call.sub("TEXT", code)
    return used, code


def used_in_python(source: str) -> tuple[set[str], set[str]]:
    """(the texts that tr() is given, every other Bulgarian string that is not a docstring)"""
    tree, used, inside = ast.parse(source), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and not isinstance(node.args[0], ast.Name):
            parts = [node.args[0].body, node.args[0].orelse] if isinstance(node.args[0], ast.IfExp) else [node.args[0]]
            for part in parts:
                assert isinstance(part, ast.Constant), f"line {node.lineno}: tr() needs the text itself"
                used.add(part.value)
                inside.add(part)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
            inside.add(node.body[0].value)
    rest = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n not in inside and isinstance(n.value, str) and CYRILLIC.search(n.value)}
    return used, rest


def scripts() -> dict[str, tuple[set[str], str]]:
    return {f.name: used_in_script(f.read_text("utf-8")) for f in sorted(STATIC.glob("*.js"))}


def modules() -> dict[str, tuple[set[str], set[str]]]:
    return {f.stem: used_in_python(f.read_text("utf-8")) for f in sorted(CODE.glob("*.py")) if f.stem != "texts"}


def html_used() -> set[str]:
    return {text for name in PAGES for text in lang.html_texts((STATIC / name).read_text("utf-8"))} - {OWN_NAME}


class TextsTest(unittest.TestCase):
    """texts.py against the code."""

    def used(self) -> set[str]:
        return html_used().union(NOTES, {backup.README}, *(u for u, _ in scripts().values()), *(u for u, _ in modules().values()))

    def test_every_text_of_the_code_is_in_both_languages(self):
        self.assertEqual(self.used() - ENGLISH.keys(), set())

    def test_every_text_in_both_languages_is_used(self):
        self.assertEqual(ENGLISH.keys() - self.used(), set())

    def test_the_two_versions_have_the_same_values_and_forms(self):
        for bulgarian, english in ENGLISH.items():
            forms = [[sorted(set(re.findall(r"\{(\w+)\}", form))) for form in text.split("|")] for text in (bulgarian, english)]
            self.assertEqual(*forms, bulgarian)
            self.assertIn(len(forms[0]), (1, 2), bulgarian)
            self.assertTrue(english.isascii() and english.strip(), english)
            self.assertEqual(bulgarian[-1] in ".!?:\u2026", english[-1] in ".!?:", bulgarian)  # the code adds something after it

    def test_no_text_is_twice_in_the_table(self):
        table = next(n.value for n in ast.parse((CODE / "texts.py").read_text("utf-8")).body if isinstance(n, ast.Assign))
        keys = [ast.literal_eval(k) for k in table.keys]
        self.assertEqual(len(keys), len(set(keys)))

    def test_no_script_has_a_text_that_is_not_translated(self):
        for name, (_, code) in scripts().items():
            if name == "lang.js":
                code = re.sub(r"const FIELDS = .*", "", code)  # the words of the search, in both languages
            left = [line.strip() for line in code.splitlines() if CYRILLIC.search(line)]
            self.assertEqual(left, [], name)
            self.assertEqual(re.findall(r"(?<!const )\b(?:tr|plural)\((?!\w*, text).{0,40}", code), [], f"{name}: the text itself must be in the call")

    def test_no_message_of_the_server_is_not_translated(self):
        found = {name: rest for name, (_, rest) in modules().items()}
        for name in ("ai", "kinds", "models", "ocr", "server", "session", "undo"):
            self.assertEqual(found.get(name, set()), set(), name)
        self.assertEqual(found["window"], {" не отвори прозорец, код "})  # for the terminal
        self.assertEqual({text for text in found["lang"] if not text.startswith("[")}, set(NOTES))
        self.assertEqual(len(found["backup"]), 1)   # the README, used by its name
        self.assertEqual(len(found["verify"]), 1)   # the request to Claude
        self.assertEqual(len(found["autotag"]), 1)  # names of folders that are no tags
        sentences = {text for text in found["db"] if " " in text}  # the rest are endings of words
        self.assertEqual(sentences, {"документ, фактура, скрийншот", "снимка на "})  # both are data

    def test_the_checks_above_see_a_mistake(self):
        used, code = used_in_script('a = tr("Нов"); // коментар\nb = plural(f(x), "{n} а|{n} б", { c }); d = "Забравен"; e = tr(\'"Цитат"\');')
        self.assertEqual(used, {"Нов", "{n} а|{n} б", '"Цитат"'})
        self.assertIn("Забравен", code)
        self.assertNotIn("коментар", code)
        used, rest = used_in_python('"""Описание"""\nx = tr("едно" if y else "две", n=1)\nz = f"три {x}"')
        self.assertEqual((used, rest), ({"едно", "две"}, {"три "}))

    def test_a_page_in_english(self):
        for name in PAGES:
            html = (STATIC / name).read_text("utf-8")
            self.assertEqual(lang.page(html, "bg"), html)  # exactly as it is in the file
            english = lang.page(html, "en")
            self.assertIn('<html lang="en">', english)
            self.assertIn("<title>Gallery</title>", english)
            table = re.search(r'<script type="application/json" id="texts">(.*?)</script>', english)
            self.assertEqual(json.loads(table[1]), ENGLISH)
            left = set(CYRILLIC.findall(english.replace(table[0], "").replace(OWN_NAME, "")))
            self.assertEqual(left, set(), name)
            self.assertEqual(english.count("<"), html.count("<") + 2)  # the script and nothing else


class TextTest(unittest.TestCase):
    """A message that is made now and said later."""

    def test_it_is_bulgarian_and_can_be_said_in_english(self):
        text = tr("В тази папка няма снимки: {path}", path="/a/{path}/{x}")
        self.assertEqual(text, "В тази папка няма снимки: /a/{path}/{x}")
        self.assertEqual(say(text, "bg"), text)
        self.assertEqual(say(text, "en"), "There are no photos in this folder: /a/{path}/{x}")

    def test_numbers(self):
        for n, bulgarian, english in ((0, "0 папки", "0 folders"), (1, "1 папка", "1 folder"), (2, "2 папки", "2 folders")):
            text = tr("{n} папка|{n} папки", n=n)
            self.assertEqual((text, say(text, "en")), (bulgarian, english))

    def test_one_message_in_another(self):
        inner = ValueError(tr("Няма такава снимка"))
        text = joined("\n", [tr("Нещо се обърка: {why}", why=said(inner)), "/път", tr("видео")])
        self.assertEqual(text, "Нещо се обърка: Няма такава снимка\n/път\nвидео")
        self.assertEqual(say(text, "en"), "Something went wrong: There is no such photo\n/път\nvideo")
        self.assertEqual(said(OSError(2, "No such file")), "[Errno 2] No such file")

    def test_data_of_the_user_is_not_touched(self):
        data = {"tags": ["видео", "Снимки"], "skipped": {tr("видео"): 2}, "label": tr("завъртане"), "n": 1, "no": None}
        self.assertEqual(render(data, "bg"), data)
        self.assertEqual(render(data, "en"), {"tags": ["видео", "Снимки"], "skipped": {"video": 2}, "label": "rotation", "n": 1, "no": None})

    def test_reasons_from_the_database(self):
        for note in NOTES:
            old = re.sub(r"\{\w+\}", "ток, вода", note)
            self.assertEqual(stored(old), old)
            self.assertIsInstance(stored(old), Text, note)
            self.assertEqual(say(stored(old), "en"), re.sub(r"\{\w+\}", "ток, вода", ENGLISH[note]))
        self.assertEqual(say(stored("в текста има „ток“"), "en"), 'the text has "ток"')
        self.assertEqual(say(stored("в заглавието има „договор“, „наем“"), "en"), 'the title has "договор", "наем"')
        self.assertEqual(say(stored("нещо старо"), "en"), "нещо старо")
        self.assertIsNone(stored(None))


class ChoiceTest(ServerCase):
    """The setting, and everything that the server says."""

    def choose(self, language):
        return ask(self.url + "/api/settings", {"language": language})

    def refused(self, path, body=None) -> tuple[int, str]:
        with self.assertRaises(urllib.error.HTTPError) as e:
            ask(self.url + path, body)
        with e.exception:
            return e.exception.code, json.loads(e.exception.read())["error"]

    def page(self, path="/", url=None) -> str:
        with urllib.request.urlopen((url or self.url) + path, timeout=10) as r:
            return r.read().decode()

    def test_bulgarian_is_the_default(self):
        self.assertEqual(lang.chosen(self.db), "bg")  # no database at all
        self.assertEqual(ask(self.url + "/api/auto")["settings"]["language"], "bg")
        self.assertIn('<html lang="bg">', self.page())
        old = self.data / "old.db"  # of an older version, where nobody has chosen
        import sqlite3
        conn = sqlite3.connect(old)
        conn.executescript((Path(__file__).parent / "old-schema.sql").read_text("utf-8"))
        conn.close()
        self.assertEqual(lang.chosen(old), "bg")
        conn = db.connect(old)
        self.addCleanup(conn.close)
        self.assertEqual(db.get_settings(conn)["language"], "bg")

    def test_the_choice_is_kept_and_a_wrong_one_is_refused(self):
        before = ask(self.url + "/api/auto")["settings"]
        self.assertEqual(self.choose("en")["settings"], {**before, "language": "en"})
        for wrong in ("de", "", "EN", None, 1):
            self.assertEqual(self.refused("/api/settings", {"language": wrong, "ocr_enabled": "1"}), (400, "Invalid value of the setting language"))
        self.assertEqual(ask(self.url + "/api/auto")["settings"], {**before, "language": "en"})

        again = serve(self.db, self.data / "thumbs", "127.0.0.1", 0, Session(self.db))  # the next start, on another port
        threading.Thread(target=again.serve_forever, daemon=True).start()
        self.addCleanup(again.server_close)
        self.addCleanup(again.shutdown)
        self.assertNotEqual(again.server_address[1], self.httpd.server_address[1])
        url = f"http://127.0.0.1:{again.server_address[1]}"
        self.assertIn('<html lang="en">', self.page("/", url))
        self.choose("bg")
        self.assertIn('<html lang="bg">', self.page("/", url))
        self.assertEqual(self.refused("/api/settings", {"language": "de"}), (400, "Невалидна стойност на настройката language"))

    def test_only_the_language_makes_no_work(self):
        self.session.tagger = tagger = mock.Mock(ok=True, status={"state": "ready", "message": tr("Готово: {n} автоматични тага", n=4)})
        httpd = serve(self.db, self.data / "thumbs", "127.0.0.1", 0, self.session)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        self.assertEqual(ask(url + "/api/auto")["status"]["message"], "Готово: 4 автоматични тага")
        ask(url + "/api/settings", {"language": "en"})
        tagger.request.assert_not_called()
        self.assertEqual(ask(url + "/api/auto")["status"]["message"], "Done. Automatic tags: 4")  # it was made before the change
        ask(url + "/api/settings", {"language": "en", "max_auto_tags": "3"})
        tagger.request.assert_called_once()

    def test_what_was_made_in_one_language_is_said_in_the_other(self):
        (self.a / "клип.mp4").write_bytes(b"x")
        self.open(self.a)
        ids = [i["id"] for i in ask(self.url + "/api/images")["items"]]
        ask(self.url + "/api/tags/add", {"ids": ids, "tags": ["море", "плаж"]})
        conn = self.conn()
        ocr.set_rule(conn, "бойлер", "уреди")
        with conn:
            conn.execute("INSERT INTO ocr(image_id, text, norm, mtime) VALUES (?, 'Бойлер 80 л', 'бойлер 80 л', 0)", (ids[0],))
        autotag.retag(conn)
        note = "SELECT note FROM image_tags WHERE source = 'text'"
        self.assertEqual(conn.execute(note).fetchone()[0], "в текста има „бойлер“")
        backup.make(conn, self.db, "auto")

        reasons = {}
        for language in ("bg", "en"):
            self.choose(language)
            item = next(i for i in ask(self.url + "/api/images")["items"] if i["id"] == ids[0])
            reasons[language] = (item["info"]["уреди"]["note"], ask(self.url + "/api/tags/photos?tag=" + urllib.request.quote("уреди"))[0]["info"]["note"],
                                 ask(self.url + "/api/start")["skipped"], ask(self.url + "/api/backups")["copies"][0]["title"],
                                 self.refused("/api/undo", {"id": 99})[1], self.refused("/api/folders?path=/no/such")[1])
            self.assertEqual(item["tags"][:2], ["море", "плаж"])
        self.assertEqual(reasons["bg"], ("в текста има „бойлер“", "в текста има „бойлер“", {"видео": 1}, "Автоматично",
                                         "Това вече не може да се отмени, защото след него има друго действие", "Папката не съществува: /no/such"))
        self.assertEqual(reasons["en"], ('the text has "бойлер"', 'the text has "бойлер"', {"video": 1}, "Automatic",
                                         "This cannot be undone any more, because there is another action after it", "The folder does not exist: /no/such"))
        autotag.retag(conn)  # what is written does not depend on the language
        self.assertEqual(conn.execute(note).fetchone()[0], "в текста има „бойлер“")
        self.assertEqual(ask(self.url + "/api/undo", {})["label"], "adding море, плаж")

    def test_a_folder_that_did_not_open(self):
        empty = self.base / "празна"
        empty.mkdir()
        self.assertEqual(self.open(empty)["message"], f"В тази папка няма снимки: {empty}")
        self.choose("en")
        self.assertEqual(ask(self.url + "/api/open")["message"], f"There are no photos in this folder: {empty}")

    def test_the_export_and_a_restored_copy(self):
        conn = self.know(self.a)
        copy = backup.make(conn, self.db)
        self.choose("en")
        with zipfile.ZipFile(io.BytesIO(backup.export(conn))) as z:
            self.assertIn("The photos are not here.", z.read("README.txt").decode())
        ask(self.url + "/api/backups/restore", {"name": copy.name})
        self.assertEqual(lang.chosen(self.db), "en")  # the copy is from before the choice
        self.choose("bg")
        with zipfile.ZipFile(io.BytesIO(backup.export(conn))) as z:
            self.assertIn("Снимките не са тук.", z.read("README.txt").decode())

    def test_messages_on_the_desktop(self):
        told = []
        with (mock.patch.object(window, "has_display", lambda: True), mock.patch.object(window.shutil, "which", lambda name: name),
              mock.patch.object(window, "_run", lambda *command: told.append(" ".join(command))), mock.patch.object(window, "language", lambda: lang.chosen(self.db))):
            for language in ("bg", "en"):
                self.choose(language)
                window.notify(tr("Снимките още се обработват. Програмата ще спре сама, когато свърши."))
                window.show_error(tr("Галерията не можа да се стартира: {why}", why="x"))
        self.assertIn("Снимките още се обработват", told[0])
        self.assertIn("--title=Галерия", told[1])
        self.assertIn("The photos are still being processed", told[2])
        self.assertIn("--title=Gallery", told[3])
        self.assertIn("The gallery could not start: x", told[3])
        self.assertEqual([t for t in told[2:] if CYRILLIC.search(t)], [])


if __name__ == "__main__":
    unittest.main()
