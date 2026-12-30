"""The trial ways of searching, with invented texts. No model is loaded."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import search_trials as trials  # noqa: E402


def corpus(folder: str, *images: tuple) -> trials.Corpus:
    """images: (path, text, tag, tag...)"""
    (Path(folder) / "corpus").mkdir()
    conn = sqlite3.connect(Path(folder) / "corpus" / "gallery.db")
    conn.executescript("""CREATE TABLE images(id INTEGER PRIMARY KEY, path, kind, rotation, taken, mtime, missing);
        CREATE TABLE ocr(image_id, text, file_mtime); CREATE TABLE tags(id INTEGER PRIMARY KEY, name UNIQUE); CREATE TABLE image_tags(image_id, tag_id);""")
    for n, (path, text, *tags) in enumerate(images, 1):
        conn.execute("INSERT INTO images VALUES (?, ?, 'document', 0, NULL, 0, 0)", (n, path))
        conn.execute("INSERT INTO ocr VALUES (?, ?, NULL)", (n, text))
        for tag in tags:
            conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (tag,))
            conn.execute("INSERT INTO image_tags SELECT ?, id FROM tags WHERE name = ?", (n, tag))
    conn.commit()
    conn.close()
    return trials.Corpus(Path(folder))


class ReaderTest(unittest.TestCase):
    def test_letters_that_bulgarian_does_not_have(self):
        for read, right in (("дъргат съда", "дъргат съда"), ("дьрво и вьпрос", "дърво и въпрос"), ("шофьор и синьо", "шофьор и синьо"), ("ДЬРЖАВА", "ДЪРЖАВА"), ("сыд", "съд"),
                            ("дoгoвop", "договор"), ("PDF и Word", "PDF и Word"), ("№ 12 от 5.3.2021", "№ 12 от 5.3.2021")):
            self.assertEqual(right, trials.bulgarian_letters(read))

    def test_another_reader_replaces_only_texts_that_nobody_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            corpus(folder, ("/a/1.jpg", "шум"), ("/a/2.jpg", "проверен текст"), ("/a/3.jpg", ""), ("/a/4.jpg", "останал"))
            with sqlite3.connect(Path(folder) / "corpus" / "gallery.db") as conn:
                conn.execute("UPDATE ocr SET file_mtime = 1 WHERE image_id = 2")
            conn.close()
            read = Path(folder) / "cache" / "ocr" / "new"
            read.mkdir(parents=True)
            for i, text in ((1, "вьпрос"), (2, "грешен"), (3, "намерен"), (99, "няма такава снимка")):
                (read / f"{i}.txt").write_text(text, "utf-8")
            self.assertEqual({1: "въпрос", 2: "проверен текст", 3: "намерен", 4: "останал"}, trials.Corpus(Path(folder), "new").texts)


class PartsTest(unittest.TestCase):
    def test_dates_in_every_way_they_are_written(self):
        for text in ("на 05.03.2021 г.", "5.3.2021", "05/03/21", "2021-03-05", "5 март 2021 г.", "5-ти март 2021", "March 5, 2021", "5 mar 2021", "05. 03. 2021", "05.III.2021"):
            self.assertEqual([(2021, 3, 5)], [d[:3] for d in trials.dates(text)], text)
        self.assertEqual([(2021, 3, 0)], [d[:3] for d in trials.dates("за март 2021")])
        self.assertEqual([(1978, 11, 2)], [d[:3] for d in trials.dates("2.11.78")])

    def test_what_is_not_a_date(self):
        for text in ("1.2.3.4", "45.03.2021", "05.13.2021", "0888 123 456", "чл. 12, ал. 3", "версия 10.4.21.7"):
            self.assertEqual([], trials.dates(text), text)

    def test_amounts_in_one_form(self):
        for text in ("3 268,00 лв.", "3268.00", "3.268,00", "3268"):
            self.assertEqual(["3268"], [a for a, _ in trials.amounts(text)], text)
        self.assertEqual(["12,5", "3"], [a.replace("50", "5") for a, _ in trials.amounts("12,50 и 3")])
        self.assertEqual([], trials.amounts("AB1234"))

    def test_words_that_differ_a_little(self):
        self.assertEqual(1, trials.near("договор", "догвор", 2))
        self.assertEqual(1, trials.near("договор", "доогвор", 2))  # two letters changed places
        self.assertEqual(0, trials.near("дом", "дом", 1))
        self.assertIsNone(trials.near("договор", "разговори", 2))

    def test_the_quick_look_at_the_letters_loses_no_similar_word(self):
        with tempfile.TemporaryDirectory() as folder:
            words = trials.Words(corpus(folder, ("/a/1.jpg", "договор догвор доогвор договри договорка разговор поговорка велосипед фактура фактури протокол")), "none")
            for term in ("договор", "велосипет", "фактурa", "протокопл", "дговор"):
                most = 1 if len(term) < 8 else 2
                every = [(t, d) for t in words.known if (d := trials.near(term, t, most))]
                self.assertEqual(sorted(t for t, d in every if d == min(d for _, d in every)), sorted(t for t, _ in words.similar(term)), term)

    def test_stems_of_one_word_are_the_same(self):
        for forms in ("договор договори договорът договора", "книга книги книгата книгите", "вестник вестници вестникът"):
            self.assertEqual(1, len(set(map(trials.lucene, forms.split()))), forms)

    def test_plurals_that_are_another_word_and_sounds_that_change(self):
        for forms in ("дете деца децата", "ръка ръката ръце", "плочица плочици плочицата", "хляб хлябът хлебове", "човек хора", "подлога подлози"):
            self.assertEqual(1, len(set(map(trials.bulgarian, forms.split()))), forms)
        self.assertNotEqual(trials.bulgarian("маса"), trials.bulgarian("масло"))

    def test_forms_of_one_word_have_a_common_stem(self):
        for forms in ("къща къщи къщата къщите", "документ документа документи документът", "заплата заплати заплатата заплатите", "рецепта рецепти рецептата",
                      "дарение дарения дарението даренията", "декларация декларации декларацията декларациите", "пенсия пенсии пенсията", "билет билета билети билетите",
                      "нощ нощта нощи", "заповед заповедта заповеди", "акт акта актът актове актовете", "куче кучета кучето кучетата", "прозорец прозореца прозорци прозорците",
                      "език езика езици езиците", "бял бяла бели белият", "нотариален нотариална нотариални нотариалният", "ръка ръце ръцете", "път пътя пътища", "случай случаи случая"):
            first, *others = [set(trials.readings(w)) for w in forms.split()]
            self.assertTrue(all(first & other for other in others), (forms, first, others))
        for a, b in (("кола", "колет"), ("договор", "дого"), ("сметка", "сметана"), ("пица", "писмо")):
            self.assertFalse(set(trials.readings(a)) & set(trials.readings(b)), (a, b))

    def test_pieces_begin_with_the_end_of_the_one_before(self):
        lines = [f"ред {n} " + "дума " * 10 for n in range(20)]
        pieces = trials.chunks("\n".join(lines), 200, 70)
        self.assertTrue(all(len(p) <= 200 + 70 for p in pieces))
        self.assertEqual([" ".join(x.split()) for x in lines], list(dict.fromkeys(x for p in pieces for x in p.splitlines())))
        self.assertEqual(pieces[0].splitlines()[-1], pieces[1].splitlines()[0])
        self.assertEqual([], trials.chunks(""))
        self.assertEqual(2, len(trials.chunks("а" * 150, 100, 0)))

    def test_a_piece_knows_where_in_the_text_it_is(self):
        text = "  Договор   за наем\n\n\t на лодка\r\n" + "много думи на един ред " * 12 + "\nПодпис:   Ана  "
        found = trials.pieces(text, 100, 40)
        self.assertEqual(trials.chunks(text, 100, 40), [piece for piece, _, _ in found])
        for piece, start, stop in found:
            self.assertEqual(piece.split(), text[start:stop].split())
            self.assertFalse(text[start].isspace())
        self.assertEqual((2, len(text) - 2), (found[0][1], found[-1][2]))


class WordsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.corpus = corpus(
            folder.name,
            ("/a/scan1.jpg", "Договор за наем на лодка. Дата: 05.03.2021 г. Цена 1 250,00 лв.", "лодка"),
            ("/a/scan2.jpg", "Гаранционна карта на велосипед, номер 77123456, 14 май 2020 г."),
            ("/a/scan3.jpg", "Рецепта за кекс с орехи и с мед, лодка от тесто, още една лодка и пак лодка"),
        )

    def found(self, query: str, **options) -> list[int]:
        return [i for i, _ in trials.best(trials.Words(self.corpus, **options).scores(query))]

    def test_other_forms_and_no_matter_which_words_are_missing(self):
        self.assertEqual([3, 1], sorted(self.found("лодките"), reverse=True))
        self.assertEqual(1, self.found("къде е договорът за наема")[0])
        self.assertEqual([], self.found("самолет"))

    def test_the_share_of_the_words_that_are_there(self):
        self.assertEqual(1, self.found("наем на лодка", power=2)[0])
        self.assertEqual([1], self.found("наем на лодка", cover=0.9))

    def test_a_date_and_an_amount_written_in_another_way(self):
        self.assertEqual([1], self.found("5 март 2021", numbers=True))
        self.assertEqual([2], self.found("14.05.2020", numbers=True))
        self.assertEqual([1], self.found("1250 лева", numbers=True))
        self.assertEqual([2], self.found("123456", numbers=True))  # a part of a long number

    def test_a_longer_word_that_begins_with_the_searched_one(self):
        self.assertEqual([], self.found("гаранц"))
        self.assertEqual([2], self.found("гаранц", prefix=0.5))

    def test_one_common_word_of_a_long_search_is_worth_little(self):
        whole = trials.Words(self.corpus, power=2, of_one=True)
        self.assertAlmostEqual(1, max(whole.scores("велосипед").values()))
        self.assertLess(max(whole.scores("лодка самолет ракета влак").values()), 0.2)

    def test_the_mix_takes_the_best_of_both(self):
        class Near:
            def scores(self, query):
                return {2: 0.4, 3: 0.2, 1: -0.1}

        mix = trials.Mix(trials.Words(self.corpus, power=2, of_one=True), (Near(), 1.0))
        self.assertEqual([2, 3], [i for i, _ in trials.best(mix.scores("самолет"))])
        self.assertEqual(1, trials.best(mix.scores("договор за наем"))[0][0])

    def test_tags_that_are_not_in_the_index_are_found_by_name(self):
        for query, right in (("лодка", 1), ("лодките", 1), ("лодкя", 1)):
            self.assertEqual(right, self.found(query, stemmer="bg", tags_apart=1.5, fuzzy=True)[0], query)
        words = trials.Words(self.corpus, tags_apart=1.5)
        self.assertNotIn("", [r[0] for r in words.conn.execute("SELECT path FROM words")])
        self.assertEqual({""}, {r[0] for r in words.conn.execute("SELECT tags FROM words")})

    def test_the_numbers_of_a_date_are_not_searched_apart(self):
        with tempfile.TemporaryDirectory() as folder:
            words = trials.best_words(corpus(folder, ("/a/1.jpg", "текст")))
        self.assertEqual(["date20260614"], words.asked("14 юни 2026"))
        self.assertEqual(["date20260614", "n24,50", *words.stem("фактура")], words.asked("фактура от 14.06.2026 за 24,50 лв"))

    def test_the_digits_decide_when_the_letters_before_a_number_are_read_wrong(self):
        with tempfile.TemporaryDirectory() as folder:
            words = trials.final_words(corpus(folder, ("/a/1.jpg", "вх. номер DK55501234/09.02.2021"), ("/a/2.jpg", "вх. номер ДК77701234")))
        self.assertEqual({1: 1.0}, words.scores("ДК55501234"))

    def test_a_date_in_a_long_document_is_worth_as_much_as_in_a_short_one(self):
        long = "Протокол от 14.06.2026 г. " + " ".join(f"дума{n} описание точка{n}" for n in range(300))
        with tempfile.TemporaryDirectory() as folder:
            c = corpus(folder, ("/a/1.jpg", long), ("/a/2.jpg", "бележка 14.06.2026"), ("/a/писма/3.jpg", "друго"), *((f"/a/{n}.jpg", "") for n in range(4, 60)))
        now, new = (words.scores("14 юни 2026") for words in (trials.best_words(c, tags_apart=1.5), trials.final_words(c)))
        self.assertLess(now[1], 0.2)
        self.assertEqual({1: 1.0, 2: 1.0}, new)

    def test_words_of_the_path_that_are_not_in_the_index(self):
        for query, right in (("писма", 3), ("писмо", 3), ("договор", 1)):
            with tempfile.TemporaryDirectory() as folder:
                c = corpus(folder, ("/a/1.jpg", "договор за наем"), ("/a/2.jpg", ""), ("/a/писма/3.jpg", ""))
            words = trials.final_words(c)
            self.assertEqual(right, trials.best(words.scores(query))[0][0], query)
        self.assertEqual([1], [i for i, in words.conn.execute("SELECT rowid FROM words")])

    def test_names_of_tags_are_compared_by_meaning_but_not_on_photos(self):
        with tempfile.TemporaryDirectory() as folder:
            c = corpus(folder, ("/a/1.jpg", "", "автомобил"), ("/a/2.jpg", "", "храна"), ("/a/3.jpg", "", "автомобил"), ("/a/4.jpg", "", "дърво", "море", "къща"), ("/a/5.jpg", ""))
        c.images[3]["kind"] = "photo"
        near = {"кола": (1, 0), "автомобил": (0.95, 0.3), "храна": (0, 1), "дърво": (0.1, 0.9), "море": (0, 1), "къща": (0.1, 1)}
        names = trials.TagNames(c, SimpleNamespace(vector=lambda t: np.array(near[t]) / np.linalg.norm(near[t])))
        self.assertEqual({1}, set(names.scores("кола")))
        nothing = SimpleNamespace(scores=lambda query: {})
        text = SimpleNamespace(scores=lambda query: {1: 0.5, 2: 0.5, 3: 0.5, 5: 0.5})
        self.assertEqual(1, trials.best(trials.OneList(nothing, text, names=names).scores("кола"))[0][0])
        c.tags.clear()
        self.assertEqual({}, trials.TagNames(c, None).scores("кола"))

    def test_one_list_takes_the_better_of_text_and_look(self):
        class Near:
            def __init__(self, **scores):
                self.found = {int(k[1:]): v for k, v in scores.items()}

            def scores(self, query):
                return self.found

        text, look = Near(i1=0.80, i2=0.90), Near(i1=0.01, i2=0.02, i3=0.09)  # numbers of a different size
        words = trials.Words(self.corpus, power=2, of_one=True)
        self.assertEqual({1: -1, 2: 1}, {i: round(z) for i, z in trials.standing(text.found).items()})
        self.assertEqual([3, 2, 1], [i for i, _ in trials.best(trials.OneList(words, text, look).scores("самолет"))])
        self.assertEqual([1, 2, 3], sorted(i for i, _ in trials.best(trials.OneList(words, text, look).scores("гаранция"))))
        self.assertEqual(2, trials.best(trials.OneList(words, text, look).scores("велосипед"))[0][0])
        self.assertEqual({}, trials.standing({}))
        pages = Near(i1=0.9, i4=0.1)  # 1 is a page with text: both count; 4 has no text; the pages are measured only among themselves
        both = trials.OneList(words, text, look, pages=pages, both=(0.5, 0.25)).scores("самолет")
        self.assertAlmostEqual(0.1 * (0.5 * -1 + 0.25 * 1), both[1])
        self.assertAlmostEqual(-0.1, both[4])
        self.assertAlmostEqual(trials.OneList(words, text, look).scores("самолет")[3], both[3])

    def test_one_model_for_photos_and_pages_is_asked_once(self):
        nothing, asked = SimpleNamespace(scores=lambda query: {}), []
        text, near = SimpleNamespace(scores=lambda query: {1: 0.6, 2: 0.4}), {1: 0.1, 2: 0.3, 3: 0.2, 4: 0.9}
        look = SimpleNamespace(scores=lambda query: asked.append(query) or near)
        apart = SimpleNamespace(scores=lambda query: {i: near[i] for i in (1, 2)})
        self.assertEqual(trials.OneList(nothing, text, look, pages=apart).scores("самолет"), trials.OneList(nothing, text, look, pages={1, 2}).scores("самолет"))
        self.assertEqual(["самолет"] * 2, asked)

    def test_a_photo_that_stands_far_out_comes_before_a_document_that_has_the_words(self):
        words = SimpleNamespace(scores=lambda query: {1: 1.0})
        text = SimpleNamespace(scores=lambda query: {i: 0.5 + 0.01 * (i == 1) for i in range(1, 101)})
        look = SimpleNamespace(scores=lambda query: {i: 0.001 * (i % 2) + 0.2 * (i == 300) for i in range(101, 301)})
        first = lambda **more: trials.best(trials.OneList(words, text, look, share=0.05, **more).scores("рожден ден"))[0][0]
        self.assertEqual(1, first())
        self.assertEqual(300, first(lift=(4.0, 3.0)))

    def test_a_mistake_only_for_a_word_that_nothing_has(self):
        self.assertEqual([], self.found("велосипет"))
        self.assertEqual([2], self.found("велосипет", fuzzy=True))
        self.assertEqual([1, 3], sorted(self.found("лодка", fuzzy=True)))

    def test_a_text_that_is_near_to_everything_is_put_back(self):
        near = {"договор за лодка": (1, 0, 0.1), "шум хщж аоп ллл": (0.6, 0.6, 0.6), "рецепта за хляб": (0, 1, 0), "снимка": (0.5, 0.4, 0.7), "музика": (0.4, 0.5, 0.7), "лодка": (0.75, 0.1, 0.65)}

        class Model:
            def __init__(self, corpus, name):
                self.name = name

            def texts(self, texts, before=""):
                return trials.unit(np.array([near[t] for t in texts], np.float32))

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(trials, "Encoder", Model):
            c = corpus(folder, *((f"/a/{n}.jpg", text) for n, text in enumerate(("договор за лодка", "шум хщж аоп ллл", "рецепта за хляб"), 1)))
            plain, mended = trials.Vectors(c, "bekko"), trials.Vectors(c, "bekko", usual=("снимка", "музика"), much=0.75)
            self.assertEqual([2, 1, 3], [i for i, _ in trials.best(plain.scores("лодка"))])
            self.assertEqual([1, 2, 3], [i for i, _ in trials.best(mended.scores("лодка"))])
            self.assertAlmostEqual(plain.scores("лодка")[1] - 0.75 * (plain.scores("снимка")[1] + plain.scores("музика")[1]) / 2, mended.scores("лодка")[1])
        self.assertGreater(len(trials.USUAL), 100)
        self.assertEqual(len(trials.USUAL), len(set(trials.USUAL)))


class ShownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.corpus = corpus(self.tmp.name, ("/a/Хижата/IMG_20210305.jpg", "", "хижа"), ("/a/b/2.jpg", "Снимка пред хижата през пролетта"), ("/a/b/3.jpg", "", "хижа", "море"),
                             ("/a/Хижата/4.jpg", "", "море"), ("/a/b/5.jpg", "Водоснабдяване и канализация"), ("/a/b/6.jpg", "нищо общо"))

    def test_every_word_in_a_tag_or_the_path_or_anywhere(self):
        exact = trials.Exact(self.corpus).scores
        self.assertEqual(({1, 3, 4}, {1, 2, 3, 4}), exact("хижа"))
        self.assertEqual(({3, 4}, {3, 4}), exact("къде е морето до хижата?"))  # one in the tag and one in the path; къде, е and до are not looked for
        self.assertEqual(({1}, {1}), exact("202103"))  # a part of the name of a file, as today
        self.assertEqual((set(), {5}), exact("снабдяване"))  # and a long word inside a longer one
        self.assertEqual((set(), set()), exact("подводница"))
        self.assertEqual((set(), set()), exact("  "))

    def shown(self, score: dict, **more) -> dict:
        words = SimpleNamespace(scores=lambda query, corrected=True: {})
        return trials.Shown(SimpleNamespace(scores=lambda query: dict(score), words=words), self.corpus, **more).scores("хижа")

    def test_what_has_the_words_is_never_lost(self):
        found = self.shown({1: 1.4, 2: 0.1, 3: 0.2, 4: -0.3, 5: 0.7, 6: 0.3})
        self.assertEqual([1, 3, 4, 5, 2], [i for i, _ in trials.best(found)])  # 6 has neither the words nor the score
        self.assertEqual({1, 3, 4}, {i for i, s in found.items() if s >= 1})  # the tag and the path are sure, the text alone is not

    def test_only_the_near_ones_are_limited(self):
        self.assertEqual({1, 3, 4, 5, 2}, set(self.shown({5: 0.9, 6: 0.8}, most=1)))

    def test_a_large_gallery_asks_for_more(self):
        self.assertEqual({1, 3, 4, 5}, {i for i, s in self.shown({5: 1.05}).items() if s >= 1})
        with mock.patch.object(trials.Shown, "GROWN", 3):  # six images are one doubling: 1.1
            self.assertEqual({1, 3, 4}, {i for i, s in self.shown({5: 1.05}).items() if s >= 1})
            self.assertEqual({1, 3, 4, 5}, {i for i, s in self.shown({5: 1.15}).items() if s >= 1})
            self.assertEqual({1, 3, 4, 5}, {i for i, s in self.shown({5: 0.55}, sure=0.5, grow=0).items() if s >= 1})

    def test_the_words_alone_have_another_measure(self):
        words = trials.Words(self.corpus, numbers=True, power=2, of_one=True, tags_apart=1.5, paths_apart=1.0)
        found = trials.Shown(words, self.corpus, sure=0.5, least=0.1).scores("канализация")
        self.assertEqual([5], list(found))
        self.assertGreaterEqual(found[5], 1)

    def test_a_word_taken_for_a_mistake_makes_nothing_sure(self):
        words = trials.Words(self.corpus, numbers=True, fuzzy=True, power=2, of_one=True, tags_apart=1.5, paths_apart=1.0)
        search = trials.Shown(words, self.corpus, sure=0.5, least=0.03).scores
        self.assertGreaterEqual(search("водоснабдяване")[5], 1)
        self.assertEqual([5], list(found := search("водоснабдяъане")))
        self.assertLess(found[5], 1)  # it is shown, but maybe something else was meant
        found = search("водоснабдяване канализацея")  # what the other word says still counts
        self.assertEqual(words.scores("водоснабдяване канализацея", corrected=False)[5] >= 0.5, found[5] >= 1)


class KeptTest(unittest.TestCase):
    """Vectors and translations are kept, so a run can be repeated after the model is deleted."""

    def test_vectors(self):
        class Model:
            def __init__(self, corpus, name):
                self.name = name

            def texts(self, texts, before=""):
                return trials.unit(np.array([[len(t), t.count("а"), 1] for t in texts], np.float32))

        with tempfile.TemporaryDirectory() as folder:
            c = corpus(folder, ("/a/1.jpg", "договор за наем на лодка"), ("/a/2.jpg", "гаранция за велосипед"))
            with mock.patch.object(trials, "Encoder", Model):
                before = trials.Vectors(c, "bekko").scores("лодка")
            again = trials.Vectors(c, "bekko")
            self.assertEqual(before, again.scores("лодка"))
            with self.assertRaises(SystemExit):
                again.scores("велосипед")

    def test_translations(self):
        with tempfile.TemporaryDirectory() as folder:
            c = corpus(folder, ("/a/1.jpg", "договор за наем на лодка"))
            (Path(folder) / "cache").mkdir()
            (Path(folder) / "cache" / "opus-mt-bg-en-1.json").write_text('{"лодка": "boat."}', "utf-8")
            english = trials.Translator(c, beams=1)
            self.assertEqual("boat", english("лодка"))
            with self.assertRaises(SystemExit):
                english("велосипед")


class CostTest(unittest.TestCase):
    def test_a_measured_search_is_not_taken_from_an_earlier_one(self):
        asked = []

        class Model:
            def __init__(self, corpus, name):
                self.name, self.path = name, Path(folder)

            def texts(self, texts, before=""):
                asked.extend(texts)
                return trials.unit(np.array([[len(t), t.count("а"), 1] for t in texts], np.float32))

        self.addCleanup(setattr, trials.Vectors, "remember", True)
        self.addCleanup(setattr, trials.Translator, "remember", True)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(trials, "Encoder", Model):
            corpus(folder, ("/a/1.jpg", "договор за наем на лодка"), ("/a/2.jpg", "гаранция за велосипед"))
            trial = trials.Trial(lambda c: trials.OneList(trials.final_words(c), trials.Vectors(c, "bekko")), Path(folder))
            asked.clear()
            first = [trial.search("наем"), trial.search("наем")]
            self.assertEqual(["наем"], asked)
            trial.forget()
            self.assertEqual(first, [trial.search("наем"), trial.search("наем")])
            self.assertEqual(["наем"] * 3, asked)
            cost, disk = trial.index_cost(), trial.disk()
        self.assertEqual({"text_s", "texts", "words_s"}, set(cost))
        self.assertEqual(2, cost["texts"])
        self.assertEqual(2 * 3 * 4, disk["vectors"])


if __name__ == "__main__":
    unittest.main()
