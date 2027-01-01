// The two languages of the page. The Bulgarian text stands in the code and is the key: tr("Подобни на {name}", { name }).
// When the page is in English, the server has put the table of texts.py in it, so nothing is asked for and nothing blinks.

const table = document.getElementById("texts");
const ENGLISH = table ? JSON.parse(table.textContent) : {};
export const language = document.documentElement.lang;
const LOCALE = { bg: "bg-BG", en: "en-GB" }[language];

const fill = (text, values) => text.replace(/\{(\w+)\}/g, (all, key) => (key in values ? values[key] : all));
export const tr = (text, values = {}) => fill(ENGLISH[text] ?? text, values);
// plural(3, "{n} снимка|{n} снимки"): the first form is for 1. More values may follow, as for tr().
export const plural = (n, text, values = {}) => fill((ENGLISH[text] ?? text).split("|")[n === 1 ? 0 : 1], { n: number(n), ...values });

export const number = (n, options) => n.toLocaleString(LOCALE, options);
export const decimal = number(0.5).charAt(1);
// "2023-08-20 18:00:00"; at midnight only the day is known
const DAY = { day: "numeric", month: "long", year: "numeric" };
const day = new Intl.DateTimeFormat(LOCALE, DAY), moment = new Intl.DateTimeFormat(LOCALE, { ...DAY, hour: "2-digit", minute: "2-digit" });
export function dateText(text) {
  const d = new Date((text || "").replace(" ", "T"));
  return isNaN(d) ? text : (text.endsWith("00:00:00") ? day : moment).format(d);
}

// The words that say in the search box where to look. The server knows them in both languages (FIELDS in db.py).
const FIELDS = { bg: ["таг", "папка", "година"], en: ["tag", "folder", "year"] };
export const needle = (name) => `${FIELDS[language][0]}:"${name}"`;
// A search that was written while the page was in the other language, with the words of this one.
export function inThisLanguage(q) {
  const other = FIELDS[language === "bg" ? "en" : "bg"];
  return q.replace(new RegExp(`("[^"]*")|(^|[\\s,-])(${other.join("|")}):`, "giu"),
    (all, phrase, before, field) => phrase || `${before}${FIELDS[language][other.indexOf(field.toLowerCase())]}:`);
}
