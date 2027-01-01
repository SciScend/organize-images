"""The rules for words, dates, amounts and numbers, with invented texts."""

import unittest

from gallery import words


class PartsTest(unittest.TestCase):
    def test_dates_in_every_way_they_are_written(self):
        for text in ("на 05.03.2021 г.", "5.3.2021", "05/03/21", "2021-03-05", "5 март 2021 г.", "5-ти март 2021", "March 5, 2021", "5 mar 2021", "05. 03. 2021", "05.III.2021"):
            self.assertEqual([(2021, 3, 5)], [d[:3] for d in words.dates(text)], text)
        self.assertEqual([(2021, 3, 0)], [d[:3] for d in words.dates("за март 2021")])
        self.assertEqual([(1978, 11, 2)], [d[:3] for d in words.dates("2.11.78")])

    def test_what_is_not_a_date(self):
        for text in ("1.2.3.4", "45.03.2021", "05.13.2021", "0888 123 456", "чл. 12, ал. 3", "версия 10.4.21.7"):
            self.assertEqual([], words.dates(text), text)

    def test_amounts_in_one_form(self):
        for text in ("3 268,00 лв.", "3268.00", "3.268,00", "3268", "..3 268.00..", "3268лв", "3268.00лв."):
            self.assertEqual(["3268"], [a for a, _ in words.amounts(text)], text)
        self.assertEqual(["12,50", "3"], [a for a, _ in words.amounts("12,50 и 3")])

    def test_what_is_not_an_amount(self):
        for text in ("AB1234", "27.05.1983", "12бр", "2,5кг"):
            self.assertEqual([], words.amounts(text), text)

    def test_words_that_differ_a_little(self):
        self.assertEqual(1, words.near("договор", "догвор", 2))
        self.assertEqual(1, words.near("договор", "доогвор", 2))  # two letters changed places
        self.assertEqual(0, words.near("дом", "дом", 1))
        self.assertIsNone(words.near("договор", "разговори", 2))

    def test_forms_of_one_word_have_a_common_stem(self):
        for forms in ("къща къщи къщата къщите", "документ документа документи документът", "заплата заплати заплатата заплатите", "рецепта рецепти рецептата",
                      "дарение дарения дарението даренията", "декларация декларации декларацията декларациите", "пенсия пенсии пенсията", "билет билета билети билетите",
                      "нощ нощта нощи", "заповед заповедта заповеди", "акт акта актът актове актовете", "куче кучета кучето кучетата", "прозорец прозореца прозорци прозорците",
                      "език езика езици езиците", "бял бяла бели белият", "нотариален нотариална нотариални нотариалният", "ръка ръце ръцете", "път пътя пътища",
                      "случай случаи случая", "дете деца децата детето", "крак крака краката", "ден дни деня"):
            first, *others = [set(words.readings(w)) for w in forms.split()]
            self.assertTrue(all(first & other for other in others), (forms, first, others))
        for a, b in (("кола", "колет"), ("договор", "дого"), ("сметка", "сметана"), ("пица", "писмо")):
            self.assertFalse(set(words.readings(a)) & set(words.readings(b)), (a, b))


class AskedTest(unittest.TestCase):
    def find(self, query):
        return [t.find for t in words.asked(query)]

    def test_the_numbers_of_a_date_are_not_searched_apart(self):
        self.assertEqual(["date20260614"], self.find("14 юни 2026"))
        self.assertEqual(["date20260614", "n24,50", " ".join(words.readings("фактура"))], self.find("фактура от 14.06.2026 за 24,50 лв"))
        self.assertEqual(["14 юни 2026"], [t.said for t in words.asked("14 юни 2026")])

    def test_words_that_say_nothing(self):
        self.assertEqual([*words.readings("договор")], self.find("къде е договорът"))
        self.assertEqual([*words.readings("къде"), "е"], self.find("къде е"))  # nothing else was asked

    def test_one_thing_said_twice(self):
        self.assertEqual(1, len(words.asked("лодка лодка")))

    def test_strange_searches(self):
        for query in ("-", "?", "договор?", '"', '"лодка', "\U0001f6b2", "( ) *", "а" * 2000, "дума " * 400, "x'; DROP TABLE words; --", "NEAR(а б)", "date2021", "ѝ", "\x00"):
            words.asked(query)


if __name__ == "__main__":
    unittest.main()
