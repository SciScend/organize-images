// The settings window. "Vocabulary" and "Rules" save each change at once; the other two tabs wait for "Save".
import { $, api, ask, btn, busy, confirmAsk, el, fail, note, photos, plural, toast } from "/static/ui.js";
import { needle, setView } from "/static/gallery.js";
import { autoInfo, ocrInfo, poll, setInfo } from "/static/status.js";

const KEYS = ["auto_enabled", "learn_enabled", "folder_enabled", "vocab_threshold", "learn_similarity", "max_auto_tags",
  "ocr_enabled", "ocr_scope", "ocr_tags", "text_learn_enabled", "text_learn_confidence", "texts_dir", "opus_enabled", "by_kind_enabled"];
const box = $("settings"), field = (k) => $("s_" + k);
let tab = "general", saved = "";

const values = () => Object.fromEntries(KEYS.map((k) => { const e = field(k); return [k, e.type === "checkbox" ? (e.checked ? "1" : "0") : e.value]; }));
const dirty = () => JSON.stringify(values()) !== saved;

export async function openSettings(name) {
  let vocab, rules, claude;
  try {
    const [auto, v, r] = await Promise.all([api("/api/auto"), api("/api/vocab"), api("/api/rules")]);
    setInfo(auto.status, auto.ocr); claude = auto.claude; vocab = v; rules = r;
    for (const k of KEYS) {
      const e = field(k), v = auto.settings[k];
      if (e.type === "checkbox") { e.checked = v === "1"; continue; }
      if (e.tagName === "SELECT" && ![...e.options].some((o) => o.value === v)) e.append(el("option", { value: v }, v));
      e.value = v;
    }
  } catch (e) { return fail(e); }
  saved = JSON.stringify(values());
  const cmd = (ocrInfo.message || "").match(/sudo .+$/);
  $("ocrMissing").hidden = ocrInfo.available;
  if (!ocrInfo.available) $("ocrMissing").replaceChildren(note([(ocrInfo.message || "").replace(cmd ? cmd[0] : "", "").trim(), " ", cmd && el("code", {}, cmd[0]), " След това рестартирайте галерията."].filter(Boolean), "warn"));
  field("ocr_enabled").disabled = !ocrInfo.available;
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
  const off = autoInfo.state === "off";
  $("setStatus").replaceChildren(...(autoInfo.state === "error" ? [note(autoInfo.message, "err")]
    : off ? [note(autoInfo.message && autoInfo.message !== "Изключено" ? autoInfo.message : "Фоновата обработка не работи, защото галерията е пусната с --no-auto. Настройките ще важат при следващо пускане без него.", "warn")]
      : autoInfo.message ? [el("p", { className: "muted small" }, autoInfo.message)] : []));
  $("setRun").disabled = off;
  if (changed) { if (!$("rules").contains(document.activeElement)) api("/api/rules").then(renderRules).catch(() => {}); estimate(); }
}

// ---------------------------------------------------------------- reading text
function syncForm() {
  const on = field("ocr_enabled").checked, some = field("ocr_scope").value !== "all";
  field("ocr_scope").disabled = !on; field("ocr_tags").disabled = !on || !some;
  estimate(); sync();
}
const minutes = (m) => (m < 1 ? "под минута" : m < 90 ? `около ${Math.round(m)} мин` : `около ${(m / 60).toFixed(1).replace(".", ",")} часа`);
let wait;
function estimate() {
  clearTimeout(wait);
  wait = setTimeout(async () => {
    $("ocrInfo").hidden = !ocrInfo.available;
    if (!ocrInfo.available) return;
    let e; try { e = await api("/api/ocr/estimate?" + new URLSearchParams({ ocr_scope: field("ocr_scope").value, ocr_tags: field("ocr_tags").value })); } catch (err) { return; }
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
    return el("li", {}, on, el("strong", { className: "a" }, v.tag), prompt, btn({ icon: "trash-2", kind: "quiet", small: true, title: `Изтрий от речника: ${v.tag}`, onclick: remove }));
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
const when = new Intl.DateTimeFormat("bg-BG", { day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit" });
const size = (n) => (n < 1e6 ? `${Math.max(1, Math.round(n / 1e3))} KB` : `${(n / 1e6).toLocaleString("bg-BG", { maximumFractionDigits: 1 })} MB`);
function renderCopies({ copies, folder, error }) {
  if (folder) $("copiesDir").textContent = `Папка: ${folder}`;
  $("copies").replaceChildren(...(error ? [el("li", {}, note(error, "err"))] : []), ...copies.map((c) => {
    const date = when.format(new Date(c.made.replace(" ", "T")));
    return el("li", { title: c.path }, el("div", { className: "a" }, el("strong", {}, date), el("div", { className: "muted small" }, `${c.title}, ${size(c.size)}`)),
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
field("ocr_enabled").onchange = syncForm;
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
