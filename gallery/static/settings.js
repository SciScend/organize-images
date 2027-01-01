// The settings window. "Vocabulary" and "Rules" save each change at once; the other two tabs wait for "Save".
import { $, api, ask, btn, busy, bytesText, confirmAsk, dateText, decimal, el, fail, focusLanguage, keepFocus, languageButtons, needle, note, number, photos, plural, session, toast, tr } from "/static/ui.js";
import { closeSide, setView } from "/static/gallery.js";
import { tagsPlace, tagsReturn } from "/static/tags.js";
import { autoInfo, downloadText, ocrInfo, poll, searchInfo, setInfo } from "/static/status.js";

const KEYS = ["auto_enabled", "learn_enabled", "folder_enabled", "vocab_threshold", "learn_similarity", "max_auto_tags",
  "ocr_enabled", "ocr_scope", "ocr_tags", "text_learn_enabled", "suggest_chance", "texts_dir", "opus_enabled", "by_kind_enabled", "meaning_enabled", "ocr_reader"];
const TYPED = ["vNewTag", "vNewPrompt", "rWords", "rTag", "bulkTag"];  // written, but not added yet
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
  $("opusInfo").textContent = claude ? "" : tr("Нужен е инсталиран Claude Code, а тук го няма.");
  $("textsInfo").textContent = ocrInfo.files ? tr("Сега: {folder}, записани текстове: {n}.", { folder: ocrInfo.texts_dir, n: ocrInfo.files }) : tr("Сега: {folder}.", { folder: ocrInfo.texts_dir });
  renderVocab(vocab); renderRules(rules); syncForm(); settingsStatus(false); showTab(name || tab);
  if (!box.open) box.showModal();
}
async function close() {
  if (dirty()) {
    const answer = await ask({ title: tr("Настройките не са запазени"), text: tr("Променили сте настройки, които още не важат. Да се запазят ли?"),
      buttons: [{ label: tr("Остани тук"), value: "stay", kind: "quiet" }, { label: tr("Не запазвай"), value: "drop" }, { label: tr("Запази"), value: "save", kind: "primary", focus: true }] });
    if (answer === "save") return save();
    if (answer !== "drop") return false;
  }
  box.close();
  return true;
}
async function save() {
  try { await api("/api/settings", values()); } catch (e) { fail(e); return false; }
  saved = JSON.stringify(values()); box.close();
  toast(autoInfo.state === "off" ? tr("Запазено") : tr("Запазено. Таговете се обновяват.")); poll();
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
  $("setNote").textContent = tab === "data" ? "" : instant ? tr("Промените тук се записват веднага.") : dirty() ? tr("Има незапазени промени.") : "";
}
// called after each question to the server about the background work
export async function settingsStatus(changed) {
  if (!box.open && changed !== false) return;
  renderReader(); renderSearch();
  const off = autoInfo.state === "off";
  $("setStatus").replaceChildren(...(autoInfo.state === "error" ? [note(autoInfo.message, "err")]
    : off ? [note(autoInfo.message && autoInfo.message !== tr("Изключено") ? autoInfo.message : tr("Фоновата обработка не работи, защото галерията е пусната с --no-auto. Настройките ще важат при следващо пускане без него."), "warn")]
      : autoInfo.message ? [el("p", { className: "muted small" }, autoInfo.message)] : []));
  $("setRun").disabled = off;
  if (changed) { if (!$("rules").contains(document.activeElement)) api("/api/rules").then(renderRules).catch(() => {}); estimate(); }
}

// ---------------------------------------------------------------- the models
const FOR = { text: tr("сравнява текстове по смисъл"), english: tr("превежда търсенето на английски"), look: tr("познава какво има на снимката"), reader: tr("чете текст от снимки") };
const STATE = { ready: tr("готов"), loading: tr("зарежда се"), missing: tr("не е изтеглен"), error: tr("грешка") };
const get = (keys, label) => { const b = btn({ label, icon: "download", small: true, "data-key": "get:", onclick: () => busy(b, tr("Момент..."), async () => { await api("/api/models/download", { keys }); await poll(); }) }); return b; };
const downloading = () => { const bar = el("span", { className: "progress" }, el("i")), d = searchInfo.download; bar.firstChild.style.width = `${Math.min(100, (100 * d.done) / (d.total || 1))}%`; return [downloadText(d), bar]; };
function renderSearch() {
  const models = searchInfo.models.filter((m) => m.key !== "reader"), missing = models.filter((m) => m.state === "missing" || m.state === "error");
  $("searchModels").replaceChildren(...models.map((m) => el("li", {}, el("div", { className: "a" }, el("strong", {}, m.name), el("div", { className: "muted small" }, `${FOR[m.key][0].toUpperCase()}${FOR[m.key].slice(1)}, ${bytesText(m.size)}`)),
    el("span", { className: "b small" }, STATE[m.state], m.message && el("div", { className: "muted" }, m.message)))));
  $("searchGet").hidden = !missing.length && !searchInfo.download;
  keepFocus($("searchGet"), () => $("searchGet").replaceChildren(...(searchInfo.download ? [el("div", { className: "grow small" }, downloading())]
    : missing.length ? [get(missing.map((m) => m.key), tr("Изтегли ({size})", { size: bytesText(missing.reduce((n, m) => n + m.size, 0)) }))] : [])));
  const { done, total } = searchInfo.texts;
  $("searchTexts").textContent = !total ? tr("Още няма прочетен текст.") : done >= total ? plural(total, "Готови са всички {n} текста.|Готови са всички {n} текста.")
    : `${tr("Готови са {done} от {total} текста.", { done: number(done), total: number(total) })} ${missing.length ? tr("Останалите чакат моделите.") : tr("Останалите се подготвят във фон.")}`;
  $("searchNoText").hidden = field("ocr_enabled").checked;
  if (!field("ocr_enabled").checked) {
    const box = note(tr("Текстът на документите не се чете автоматично, затова непрочетените се намират само по вид, таг и папка."));
    box.lastChild.classList.add("grow"); box.append(btn({ label: tr("Към \"Текст\""), small: true, "data-key": "text:", onclick: () => { showTab("text"); $("tab_text").focus(); } }));
    keepFocus($("searchNoText"), () => $("searchNoText").replaceChildren(box));
  }
}
function renderReader() {
  const mine = searchInfo.models.find((m) => m.key === "reader");
  if (!mine) return;
  const can = ocrInfo.available || mine.state === "ready";
  const cmd = (ocrInfo.message || "").match(/sudo .+$/);
  $("ocrMissing").hidden = can;
  if (!can) $("ocrMissing").replaceChildren(note([`${tr("Изтеглете четеца PP-OCR. Другата възможност: {why}", { why: (ocrInfo.message || "").replace(cmd ? cmd[0] : "", "").trim() })} `, cmd && el("code", {}, cmd[0]), ` ${tr("След това рестартирайте галерията.")}`].filter(Boolean), "warn"));
  if (field("ocr_enabled").disabled === can) { field("ocr_enabled").disabled = !can; syncForm(); }
  const wanted = field("ocr_reader").value === "ppocr";
  keepFocus($("readerInfo"), () => $("readerInfo").replaceChildren(...(!wanted ? [ocrInfo.tesseract ? tr("Прочетеното с PP-OCR остава, а Tesseract чете само новите снимки.") : tr("Tesseract не е инсталиран.")]
    : mine.state === "ready" ? [tr("Чете повече думи от Tesseract, но е по-бавен. Прочетеното с Tesseract се чете още веднъж.")]
      : searchInfo.download ? downloading()
        : [mine.message || tr("Чете повече думи от Tesseract, но е по-бавен. Още не е изтеглен."), " ", get(["reader"], tr("Изтегли ({size})", { size: bytesText(mine.size) }))])));
}

// ---------------------------------------------------------------- reading text
function syncForm() {
  const on = field("ocr_enabled").checked, some = field("ocr_scope").value !== "all";
  field("ocr_scope").disabled = field("ocr_reader").disabled = !on; field("ocr_tags").disabled = !on || !some;
  estimate(); sync();
}
const minutes = (m) => (m < 1 ? tr("под минута") : m < 90 ? tr("около {n} мин", { n: Math.round(m) }) : tr("около {n} часа", { n: (m / 60).toFixed(1).replace(".", decimal) }));
let wait;
function estimate() {
  clearTimeout(wait);
  wait = setTimeout(async () => {
    $("ocrInfo").hidden = !ocrInfo.available;
    if (!ocrInfo.available) return;
    let e; try { e = await api("/api/ocr/estimate?" + new URLSearchParams({ ocr_scope: field("ocr_scope").value, ocr_tags: field("ocr_tags").value, ocr_reader: field("ocr_reader").value })); } catch (err) { return; }
    const read = e.read ? tr("Прочетен е текстът на {photos}.", { photos: photos(e.read) }) : tr("Още няма прочетен текст.");
    $("ocrInfo").replaceChildren(note(`${read} ${!field("ocr_enabled").checked ? tr("Автоматичното четене е изключено.")
      : !e.pending ? tr("При тези настройки няма нови снимки за четене.")
        : tr("При тези настройки ще се прочетат още {photos}, {time}. Галерията може да се ползва през това време.", { photos: photos(e.pending), time: minutes(e.minutes) })}`));
  }, 250);
}

// ---------------------------------------------------------------- vocabulary and rules
function renderVocab(list) {
  $("vocab").replaceChildren(...list.map((v) => {
    const prompt = el("input", { className: "field b", type: "text", value: v.prompt, "aria-label": tr("Описание за модела: {tag}", { tag: v.tag }) });
    const on = el("input", { type: "checkbox", checked: v.enabled, title: tr("Включена дума"), "aria-label": tr("Включена: {tag}", { tag: v.tag }) });
    const store = () => api("/api/vocab", { tag: v.tag, prompt: prompt.value, enabled: on.checked }).then(poll, fail);
    prompt.onchange = store; on.onchange = store;
    const undo = async () => { try { renderVocab((await api("/api/vocab", { tag: v.tag, prompt: prompt.value, enabled: on.checked })).vocab); } catch (e) { fail(e); } };
    const remove = async () => {
      try { renderVocab((await api("/api/vocab/remove", { tag: v.tag })).vocab); toast(tr('Изтрита е думата "{tag}"', { tag: v.tag }), { action: tr("Отмени"), run: undo }); $("vNewTag").focus(); } catch (e) { fail(e); }
    };
    return el("li", {}, el("label", { className: "a" }, on, el("strong", {}, v.tag)), prompt, btn({ icon: "trash-2", kind: "quiet", small: true, title: tr("Изтрий от речника: {tag}", { tag: v.tag }), onclick: remove }));
  }));
  if (!list.length) $("vocab").append(el("li", {}, el("p", { className: "muted" }, tr("Речникът е празен. Добавете дума, която моделът да търси."))));
}
function renderRules(list) {
  $("rules").replaceChildren(...list.map((r) => {
    const words = el("input", { className: "field b", type: "text", value: r.words, title: tr("Думи в текста, със запетая"), "aria-label": tr("Думи за таг {tag}", { tag: r.tag }) });
    const tag = el("input", { className: "field a", type: "text", value: r.tag, list: "tagList", "aria-label": tr("Таг") });
    const change = async () => {
      try { renderRules((await api("/api/rules", { id: r.id, words: words.value, tag: tag.value })).rules); poll(); }
      catch (e) { fail(e); words.value = r.words; tag.value = r.tag; }
    };
    words.onchange = change; tag.onchange = change;
    const show = async () => { if (await close()) { $("q").value = needle(r.tag); setView(""); } };
    const undo = async () => { try { renderRules((await api("/api/rules", { words: r.words, tag: r.tag })).rules); poll(); } catch (e) { fail(e); } };
    const remove = async () => {
      try { renderRules((await api("/api/rules/remove", { id: r.id })).rules); poll(); toast(tr('Изтрито е правилото за "{tag}"', { tag: r.tag }), { action: tr("Отмени"), run: undo }); $("rWords").focus(); } catch (e) { fail(e); }
    };
    return el("li", {}, words, tag, el("span", { className: "c small" }, r.count
      ? el("button", { type: "button", className: "link", title: tr("Покажи снимките с този таг"), onclick: show }, photos(r.count)) : el("span", { className: "muted" }, photos(0))),
    btn({ icon: "trash-2", kind: "quiet", small: true, title: tr("Изтрий правилото за {tag}", { tag: r.tag }), onclick: remove }));
  }));
  if (!list.length) $("rules").append(el("li", {}, el("p", { className: "muted small" }, tr('Още няма правила. Пример: думи "ЕВН, електроенергия" дават таг "ток".'))));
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
  if (folder) $("copiesDir").textContent = tr("Папка: {folder}", { folder });
  $("copies").replaceChildren(...(error ? [el("li", {}, note(error, "err"))] : []), ...copies.map((c) => {
    const date = dateText(c.made);
    return el("li", { title: c.path }, el("div", { className: "a" }, el("strong", {}, date), el("div", { className: "muted small" }, `${c.title}, ${bytesText(c.size)}`)),
      el("span", { className: "b small" }, tr("{tags} на {photos}", { tags: plural(c.tags, "{n} ваш таг|{n} ваши тага"), photos: photos(c.photos) })),
      btn({ label: tr("Върни"), icon: "undo-2", small: true, title: tr("Върни копието от {date}", { date }), onclick: () => goBack(c, date) }));
  }));
  if (!copies.length) $("copies").append(el("li", {}, el("p", { className: "muted small" }, tr("Още няма копия."))));
}
async function goBack(c, date) {
  if (dirty() && !(await close())) return;
  if (!(await confirmAsk(tr("Да се върне ли копието от {date}?", { date }), tr("Таговете, правилата, речникът и настройките ще станат както тогава. Преди това програмата прави копие на сегашното състояние, така че и това може да се върне. Снимките не се променят."), tr("Върни копието"), "primary"))) return;
  toast(tr("Копието се връща..."), { ms: 60000 });
  try { await api("/api/backups/restore", { name: c.name }); location.replace("/"); } catch (e) { fail(e); }
}
$("copyNow").onclick = () => busy($("copyNow"), tr("Момент..."), async () => { renderCopies(await api("/api/backups", {})); toast(tr("Копието е направено")); });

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
  try { await api("/api/auto/run", {}); box.close(); toast(tr("Таговете се обновяват")); poll(); } catch (e) { fail(e); }
};
languageButtons(async () => {
  if (dirty() && !(await close())) return false;
  session.set("settings", JSON.stringify({ tab, typed: TYPED.map((id) => $(id).value), place: tagsPlace() }));
});
// The page was loaded again for the other language: what was open and written here comes back. False when that is not why.
export async function afterLanguage() {
  const kept = session.take("settings");
  if (!kept) return false;
  if (kept.place) await tagsReturn(kept.place);
  await openSettings(kept.tab);
  TYPED.forEach((id, i) => { $(id).value = kept.typed[i]; });
  focusLanguage();
  return true;
}
$("autoStatus").onclick = () => openSettings("general");
$("openSettings").onclick = () => openSettings();
