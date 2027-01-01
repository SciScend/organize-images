// The settings window. "Vocabulary" and "Rules" save each change at once; the other two tabs wait for "Save".
import { $, api, ask, btn, busy, bytesText, confirmAsk, dateText, el, fail, keepFocus, note, number, photos, plural, toast } from "/static/ui.js";
import { closeSide, needle, setView } from "/static/gallery.js";
import { autoInfo, downloadText, ocrInfo, poll, searchInfo, setInfo } from "/static/status.js";

const KEYS = ["auto_enabled", "learn_enabled", "folder_enabled", "vocab_threshold", "learn_similarity", "max_auto_tags",
  "ocr_enabled", "ocr_scope", "ocr_tags", "text_learn_enabled", "text_learn_confidence", "texts_dir", "opus_enabled", "by_kind_enabled", "meaning_enabled", "ocr_reader"];
const box = $("settings"), field = (k) => $("s_" + k);
let tab = "general", saved = "";

const values = () => Object.fromEntries(KEYS.map((k) => { const e = field(k); return [k, e.type === "checkbox" ? (e.checked ? "1" : "0") : e.value]; }));
const dirty = () => JSON.stringify(values()) !== saved;

export async function openSettings(name) {
  let vocab, rules, claude;
  closeSide();
  try {
    const [auto, v, r] = await Promise.all([api("/api/auto"), api("/api/vocab"), api("/api/rules")]);
    setInfo(auto); claude = auto.claude; vocab = v; rules = r;
    for (const k of KEYS) {
      const e = field(k), v = auto.settings[k];
      if (e.type === "checkbox") { e.checked = v === "1"; continue; }
      if (e.tagName === "SELECT" && ![...e.options].some((o) => o.value === v)) e.append(el("option", { value: v }, v));
      e.value = v;
    }
  } catch (e) { return fail(e); }
  saved = JSON.stringify(values());
  field("opus_enabled").disabled = !claude && !field("opus_enabled").checked;
  $("opusInfo").textContent = claude ? "" : "Нужен е инсталиран Claude Code, а тук го няма.";
  $("textsInfo").textContent = ocrInfo.files ? `Сега: ${ocrInfo.texts_dir}, записани текстове: ${ocrInfo.files}.` : `Сега: ${ocrInfo.texts_dir}.`;
  renderVocab(vocab); renderRules(rules); syncForm(); settingsStatus(false); showTab(name || tab);
  if (!box.open) box.showModal();
}
async function close() {
  if (dirty()) {
    const answer = await ask({ title: "Настройките не са запазени", text: "Променили сте настройки, които още не важат. Да се запазят ли?",
      buttons: [{ label: "Остани тук", value: "stay", kind: "quiet" }, { label: "Не запазвай", value: "drop" }, { label: "Запази", value: "save", kind: "primary", focus: true }] });
    if (answer === "save") return save();
    if (answer !== "drop") return false;
  }
  box.close();
  return true;
}
async function save() {
  try { await api("/api/settings", values()); } catch (e) { fail(e); return false; }
  saved = JSON.stringify(values()); box.close();
  toast(autoInfo.state === "off" ? "Запазено" : "Запазено. Таговете се обновяват."); poll();
  return true;
}
function showTab(name) {
  tab = name;
  box.querySelectorAll("[role=tab]").forEach((b) => { const on = b.dataset.tab === name; b.setAttribute("aria-selected", on); b.tabIndex = on ? 0 : -1; });
  box.querySelectorAll("[role=tabpanel]").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  $("setBody").scrollTop = 0;
  $("setStatus").hidden = name === "data";
  if (name === "data") api("/api/backups").then(renderCopies).catch(fail);
  sync();
}
function sync() {
  const instant = tab === "vocab" || tab === "rules" || tab === "data";
  $("setSave").hidden = instant && !dirty(); $("setSave").disabled = !dirty();
  $("setNote").textContent = tab === "data" ? "" : instant ? "Промените тук се записват веднага." : dirty() ? "Има незапазени промени." : "";
}
// called after each question to the server about the background work
export async function settingsStatus(changed) {
  if (!box.open && changed !== false) return;
  renderReader(); renderSearch();
  const off = autoInfo.state === "off";
  $("setStatus").replaceChildren(...(autoInfo.state === "error" ? [note(autoInfo.message, "err")]
    : off ? [note(autoInfo.message && autoInfo.message !== "Изключено" ? autoInfo.message : "Фоновата обработка не работи, защото галерията е пусната с --no-auto. Настройките ще важат при следващо пускане без него.", "warn")]
      : autoInfo.message ? [el("p", { className: "muted small" }, autoInfo.message)] : []));
  $("setRun").disabled = off;
  if (changed) { if (!$("rules").contains(document.activeElement)) api("/api/rules").then(renderRules).catch(() => {}); estimate(); }
}

// ---------------------------------------------------------------- the models
const FOR = { text: "сравнява текстове по смисъл", english: "превежда търсенето на английски", look: "познава какво има на снимката", reader: "чете текст от снимки" };
const STATE = { ready: "готов", loading: "зарежда се", missing: "не е изтеглен", error: "грешка" };
const get = (keys, label) => { const b = btn({ label, icon: "download", small: true, "data-key": "get:", onclick: () => busy(b, "Момент...", async () => { await api("/api/models/download", { keys }); await poll(); }) }); return b; };
const downloading = () => { const bar = el("span", { className: "progress" }, el("i")), d = searchInfo.download; bar.firstChild.style.width = `${Math.min(100, (100 * d.done) / (d.total || 1))}%`; return [downloadText(d), bar]; };
function renderSearch() {
  const models = searchInfo.models.filter((m) => m.key !== "reader"), missing = models.filter((m) => m.state === "missing" || m.state === "error");
  $("searchModels").replaceChildren(...models.map((m) => el("li", {}, el("div", { className: "a" }, el("strong", {}, m.name), el("div", { className: "muted small" }, `${FOR[m.key][0].toUpperCase()}${FOR[m.key].slice(1)}, ${bytesText(m.size)}`)),
    el("span", { className: "b small" }, STATE[m.state], m.message && el("div", { className: "muted" }, m.message)))));
  $("searchGet").hidden = !missing.length && !searchInfo.download;
  keepFocus($("searchGet"), () => $("searchGet").replaceChildren(...(searchInfo.download ? [el("div", { className: "grow small" }, downloading())]
    : missing.length ? [get(missing.map((m) => m.key), `Изтегли (${bytesText(missing.reduce((n, m) => n + m.size, 0))})`)] : [])));
  const { done, total } = searchInfo.texts;
  $("searchTexts").textContent = !total ? "Още няма прочетен текст." : done >= total ? `Готови са всички ${number(total)} текста.`
    : `Готови са ${number(done)} от ${number(total)} текста.${missing.length ? " Останалите чакат моделите." : " Останалите се подготвят във фон."}`;
  $("searchNoText").hidden = field("ocr_enabled").checked;
  if (!field("ocr_enabled").checked) {
    const box = note("Текстът на документите не се чете автоматично, затова непрочетените се намират само по вид, таг и папка.");
    box.lastChild.classList.add("grow"); box.append(btn({ label: "Към \"Текст\"", small: true, "data-key": "text:", onclick: () => { showTab("text"); $("tab_text").focus(); } }));
    keepFocus($("searchNoText"), () => $("searchNoText").replaceChildren(box));
  }
}
function renderReader() {
  const mine = searchInfo.models.find((m) => m.key === "reader");
  if (!mine) return;
  const can = ocrInfo.available || mine.state === "ready";
  const cmd = (ocrInfo.message || "").match(/sudo .+$/);
  $("ocrMissing").hidden = can;
  if (!can) $("ocrMissing").replaceChildren(note([`Изтеглете четеца PP-OCR. Другата възможност: ${(ocrInfo.message || "").replace(cmd ? cmd[0] : "", "").trim()} `, cmd && el("code", {}, cmd[0]), " След това рестартирайте галерията."].filter(Boolean), "warn"));
  if (field("ocr_enabled").disabled === can) { field("ocr_enabled").disabled = !can; syncForm(); }
  const wanted = field("ocr_reader").value === "ppocr";
  keepFocus($("readerInfo"), () => $("readerInfo").replaceChildren(...(!wanted ? [ocrInfo.tesseract ? "Прочетеното с PP-OCR остава, а Tesseract чете само новите снимки." : "Tesseract не е инсталиран."]
    : mine.state === "ready" ? ["Чете повече думи от Tesseract, но е по-бавен. Прочетеното с Tesseract се чете още веднъж."]
      : searchInfo.download ? downloading()
        : [mine.message || "Чете повече думи от Tesseract, но е по-бавен. Още не е изтеглен.", " ", get(["reader"], `Изтегли (${bytesText(mine.size)})`)])));
}

// ---------------------------------------------------------------- reading text
function syncForm() {
  const on = field("ocr_enabled").checked, some = field("ocr_scope").value !== "all";
  field("ocr_scope").disabled = field("ocr_reader").disabled = !on; field("ocr_tags").disabled = !on || !some;
  estimate(); sync();
}
const minutes = (m) => (m < 1 ? "под минута" : m < 90 ? `около ${Math.round(m)} мин` : `около ${(m / 60).toFixed(1).replace(".", ",")} часа`);
let wait;
function estimate() {
  clearTimeout(wait);
  wait = setTimeout(async () => {
    $("ocrInfo").hidden = !ocrInfo.available;
    if (!ocrInfo.available) return;
    let e; try { e = await api("/api/ocr/estimate?" + new URLSearchParams({ ocr_scope: field("ocr_scope").value, ocr_tags: field("ocr_tags").value, ocr_reader: field("ocr_reader").value })); } catch (err) { return; }
    const read = e.read ? `Прочетен е текстът на ${photos(e.read)}.` : "Още няма прочетен текст.";
    $("ocrInfo").replaceChildren(note(`${read} ${!field("ocr_enabled").checked ? "Автоматичното четене е изключено."
      : !e.pending ? "При тези настройки няма нови снимки за четене."
        : `При тези настройки ще се прочетат още ${photos(e.pending)}, ${minutes(e.minutes)}. Галерията може да се ползва през това време.`}`));
  }, 250);
}

// ---------------------------------------------------------------- vocabulary and rules
function renderVocab(list) {
  $("vocab").replaceChildren(...list.map((v) => {
    const prompt = el("input", { className: "field b", type: "text", value: v.prompt, "aria-label": `Описание за модела: ${v.tag}` });
    const on = el("input", { type: "checkbox", checked: v.enabled, title: "Включена дума", "aria-label": `Включена: ${v.tag}` });
    const store = () => api("/api/vocab", { tag: v.tag, prompt: prompt.value, enabled: on.checked }).then(poll, fail);
    prompt.onchange = store; on.onchange = store;
    const undo = async () => { try { renderVocab((await api("/api/vocab", { tag: v.tag, prompt: prompt.value, enabled: on.checked })).vocab); } catch (e) { fail(e); } };
    const remove = async () => {
      try { renderVocab((await api("/api/vocab/remove", { tag: v.tag })).vocab); toast(`Изтрита е думата "${v.tag}"`, { action: "Отмени", run: undo }); $("vNewTag").focus(); } catch (e) { fail(e); }
    };
    return el("li", {}, el("label", { className: "a" }, on, el("strong", {}, v.tag)), prompt, btn({ icon: "trash-2", kind: "quiet", small: true, title: `Изтрий от речника: ${v.tag}`, onclick: remove }));
  }));
  if (!list.length) $("vocab").append(el("li", {}, el("p", { className: "muted" }, "Речникът е празен. Добавете дума, която моделът да търси.")));
}
function renderRules(list) {
  $("rules").replaceChildren(...list.map((r) => {
    const words = el("input", { className: "field b", type: "text", value: r.words, title: "Думи в текста, със запетая", "aria-label": `Думи за таг ${r.tag}` });
    const tag = el("input", { className: "field a", type: "text", value: r.tag, list: "tagList", "aria-label": "Таг" });
    const change = async () => {
      try { renderRules((await api("/api/rules", { id: r.id, words: words.value, tag: tag.value })).rules); poll(); }
      catch (e) { fail(e); words.value = r.words; tag.value = r.tag; }
    };
    words.onchange = change; tag.onchange = change;
    const show = async () => { if (await close()) { $("q").value = needle(r.tag); setView(""); } };
    const undo = async () => { try { renderRules((await api("/api/rules", { words: r.words, tag: r.tag })).rules); poll(); } catch (e) { fail(e); } };
    const remove = async () => {
      try { renderRules((await api("/api/rules/remove", { id: r.id })).rules); poll(); toast(`Изтрито е правилото за "${r.tag}"`, { action: "Отмени", run: undo }); $("rWords").focus(); } catch (e) { fail(e); }
    };
    return el("li", {}, words, tag, el("span", { className: "c small" }, r.count
      ? el("button", { type: "button", className: "link", title: "Покажи снимките с този таг", onclick: show }, photos(r.count)) : el("span", { className: "muted" }, "0 снимки")),
    btn({ icon: "trash-2", kind: "quiet", small: true, title: `Изтрий правилото за ${r.tag}`, onclick: remove }));
  }));
  if (!list.length) $("rules").append(el("li", {}, el("p", { className: "muted small" }, 'Още няма правила. Пример: думи "ЕВН, електроенергия" дават таг "ток".')));
}
$("vForm").onsubmit = async (e) => {
  e.preventDefault();
  const tag = $("vNewTag").value.trim(); if (!tag) return $("vNewTag").focus();
  try { renderVocab((await api("/api/vocab", { tag, prompt: $("vNewPrompt").value })).vocab); $("vForm").reset(); $("vNewTag").focus(); poll(); } catch (err) { fail(err); }
};
$("rForm").onsubmit = async (e) => {
  e.preventDefault();
  const words = $("rWords").value.trim(), tag = $("rTag").value.trim();
  if (!words) return $("rWords").focus();
  if (!tag) return $("rTag").focus();
  try { renderRules((await api("/api/rules", { words, tag })).rules); $("rForm").reset(); $("rWords").focus(); poll(); } catch (err) { fail(err); }
};

// ---------------------------------------------------------------- copies
function renderCopies({ copies, folder, error }) {
  if (folder) $("copiesDir").textContent = `Папка: ${folder}`;
  $("copies").replaceChildren(...(error ? [el("li", {}, note(error, "err"))] : []), ...copies.map((c) => {
    const date = dateText(c.made);
    return el("li", { title: c.path }, el("div", { className: "a" }, el("strong", {}, date), el("div", { className: "muted small" }, `${c.title}, ${bytesText(c.size)}`)),
      el("span", { className: "b small" }, `${plural(c.tags, "ваш таг", "ваши тага")} на ${photos(c.photos)}`),
      btn({ label: "Върни", icon: "undo-2", small: true, title: `Върни копието от ${date}`, onclick: () => goBack(c, date) }));
  }));
  if (!copies.length) $("copies").append(el("li", {}, el("p", { className: "muted small" }, "Още няма копия.")));
}
async function goBack(c, date) {
  if (dirty() && !(await close())) return;
  if (!(await confirmAsk(`Да се върне ли копието от ${date}?`, "Таговете, правилата, речникът и настройките ще станат както тогава. Преди това програмата прави копие на сегашното състояние, така че и това може да се върне. Снимките не се променят.", "Върни копието", "primary"))) return;
  toast("Копието се връща...", { ms: 60000 });
  try { await api("/api/backups/restore", { name: c.name }); location.replace("/"); } catch (e) { fail(e); }
}
$("copyNow").onclick = () => busy($("copyNow"), "Момент...", async () => { renderCopies(await api("/api/backups", {})); toast("Копието е направено"); });

// ---------------------------------------------------------------- wiring
box.querySelectorAll("[role=tab]").forEach((b, i, all) => {
  b.onclick = () => showTab(b.dataset.tab);
  b.addEventListener("keydown", (e) => {
    const d = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
    if (d) { const next = all[(i + d + all.length) % all.length]; showTab(next.dataset.tab); next.focus(); }
  });
});
box.addEventListener("cancel", (e) => { if (e.target === box && dirty()) { e.preventDefault(); close(); } });
box.addEventListener("input", sync);
field("ocr_enabled").onchange = () => { syncForm(); renderSearch(); };
field("ocr_reader").onchange = () => { renderReader(); estimate(); };
field("ocr_scope").onchange = syncForm;
field("ocr_tags").oninput = estimate;
$("setClose").onclick = close;
$("setSave").onclick = save;
$("setRun").onclick = async () => {
  if (dirty() && !(await close())) return;
  try { await api("/api/auto/run", {}); box.close(); toast("Таговете се обновяват"); poll(); } catch (e) { fail(e); }
};
$("autoStatus").onclick = () => openSettings("general");
$("openSettings").onclick = () => openSettings();
