// The opened photo: showing, zooming and turning it, its tags, and the text read from it.
import { $, api, ask, btn, dateText, el, fail, icon, keepFocus, note, number, plural, sentence, splitTags, store, toast, tr } from "/static/ui.js";
import { changeKind, changeTags, focusPhoto, group, imageUrl, loadMore, otherGroup, pending, photoTag, requestOcr, rotate, showSimilar, sizeOf, state, suggestionRows, thumbUrl, undo } from "/static/gallery.js";
import { ocrInfo, pollSoon } from "/static/status.js";

const open = () => state.guest || state.items[state.viewIndex];

// ---------------------------------------------------------------- opening and moving
export function openViewer(index) {
  state.viewIndex = index; state.guest = null; pick = 0; docMode = savedMode();
  $("viewer").hidden = false; $("app").inert = true;
  renderViewer();
  $("viewer").focus();
}
export async function closeViewer() {
  if (!(await leaveText())) return;
  const last = state.viewIndex;
  $("viewer").hidden = true; $("viewer").classList.remove("doc"); $("app").inert = false; shown = null;
  state.viewIndex = -1; state.guest = null; resetZoom(); $("vText").replaceChildren();
  focusPhoto(last);
}
async function step(d) {
  if (!(await leaveText())) return;
  const i = state.viewIndex + (state.guest ? Math.max(0, d) : d);  // back from a copy is the photo in the list
  if (i >= state.items.length && !state.done) await loadMore();
  if (i < 0 || i >= state.items.length || state.viewIndex < 0) return;
  state.viewIndex = i; state.guest = null; pick = 0; renderViewer();
}
// The photo whose change was taken back, when it is in the list.
export async function showInViewer(it) {
  const listed = state.byId.get(it.id);
  if (!listed || open() === it || !(await leaveText()) || state.viewIndex < 0) return;
  state.viewIndex = listed.index; state.guest = null; pick = 0; renderViewer();
}
// Another copy of the opened file. It may be in the list, or left out of it by the search.
async function openCopy(it) {
  if (!(await leaveText())) return;
  const listed = state.byId.get(it.id);
  if (listed) state.viewIndex = listed.index;
  state.guest = listed ? null : state.selected.get(it.id) || it;
  pick = 0; renderViewer();
}
// The next photo with suggestions, also from the part of the list that is not loaded yet.
async function nextToReview() {
  if (!(await leaveText())) return;
  const from = state.viewIndex;
  let i = from + 1;
  for (;;) {
    while (i < state.items.length && !pending(state.items[i]).length) i++;
    if (i < state.items.length || state.done || state.failed) break;
    await loadMore();
    if (state.viewIndex !== from) return;  // moved on meanwhile
  }
  if (i >= state.items.length) i = state.items.findIndex((it) => pending(it).length);  // some were left behind
  if (i < 0) { await closeViewer(); return toast({ "": tr("Всички предложения са прегледани"), sure: tr("Сигурните предложения са прегледани"), check: tr("Предложенията за проверка са прегледани") }[group()]); }
  state.viewIndex = i; state.guest = null; pick = 0; renderViewer();
}
let slow, shown = null;
let showFound = false;  // the photo has just come, so its text is shown at the part that was found
export function renderViewer() {
  const it = open(), img = $("vImg");
  if (shown !== it.id) { shown = it.id; showFound = true; document.querySelector(".vpanel").scrollTop = 0; }
  if (img.dataset.of !== imageUrl(it)) {
    img.dataset.of = imageUrl(it); img.hidden = false;
    img.classList.add("turning"); img.src = imageUrl(it); resetZoom(); message();
    clearTimeout(slow); slow = setTimeout(() => message(tr("Снимката се зарежда..."), "", "loader-circle"), 500);
  }
  img.alt = it.name;
  $("vName").textContent = it.name; $("vName").title = it.path;
  $("vPos").textContent = state.guest ? tr("извън списъка") : tr("{n} от {total}", { n: number(state.viewIndex + 1), total: number(state.total) });
  const [w, h] = sizeOf(it);
  const line = (k, v) => v && [el("dt", {}, k), el("dd", {}, v)];
  $("vInfo").replaceChildren(...[line(tr("Път"), it.path), line(tr("Размер"), w && `${w} x ${h}`), line(tr("Снимана"), it.taken && dateText(it.taken))].filter(Boolean).flat());
  $("vOpen").href = imageUrl(it);
  $("vPrev").disabled = state.viewIndex === 0 && !state.guest;
  $("vNext").disabled = state.viewIndex >= state.total - 1;
  renderViewerKind();
  renderViewerTags();
  renderViewerCopies();
  renderViewerText();
  const next = state.items[state.viewIndex + 1]; if (next) new Image().src = imageUrl(next);  // load the neighbour ahead
}
function message(text, kind, name) {
  $("vMsg").hidden = !text;
  if (text) $("vMsg").replaceChildren(icon(name, name === "loader-circle" ? "spin" : ""), el("div", {}, text));
  $("vMsg").className = `note ${kind || ""}`.trim();
}
$("vImg").addEventListener("load", () => {
  clearTimeout(slow); $("vImg").classList.remove("turning");
  if (!$("vImg").getAttribute("src").startsWith("/thumb/")) message();
});
$("vImg").addEventListener("error", () => {
  if (!open()) return;
  clearTimeout(slow);
  const img = $("vImg"); img.classList.remove("turning");
  if (img.getAttribute("src").startsWith("/image/")) img.src = thumbUrl(open());  // TIFF for example: browsers do not show it, but the thumbnail works
  else img.hidden = true;
  explain(open());
});
// The browser says only that the photo did not come. The server knows whether the file is there.
async function explain(it) {
  const url = imageUrl(it), give = new AbortController();
  let status = 0;
  try { status = (await fetch(url, { cache: "no-store", signal: give.signal })).status; give.abort(); } catch (e) { /* no answer */ }
  if (!open() || imageUrl(open()) !== url) return;  // moved on meanwhile
  const small = $("vImg").hidden ? "" : ` ${tr("Вижда се малкото му копие.")}`;
  if (!status) message(small ? tr("Няма връзка с галерията. Вижда се малкото копие на снимката.") : tr("Няма връзка с галерията."), "err", "unplug");
  else if (status === 404) message(tr("Файлът не е на мястото си.") + (small || ` ${tr("Може да е преместен или изтрит.")}`), small ? "warn" : "err", small ? "triangle-alert" : "image-off");
  else if (small) message(tr("Браузърът не може да покаже този файл.") + small, "warn", "triangle-alert");
  else message(tr("Файлът не може да се отвори. Може да е повреден."), "err", "image-off");
}
// the connection is back: the photo may come now
export function loadAgain() {
  if (state.viewIndex < 0 || $("vMsg").hidden) return;
  delete $("vImg").dataset.of; renderViewer();
}

// ---------------------------------------------------------------- tags
export function renderViewerTags() {
  const it = open();
  if (!it) return;
  const mine = it.tags.filter((t) => !it.auto.includes(t)), waiting = pending(it);
  keepFocus($("vTags"), () => $("vTags").replaceChildren(...(mine.length
    ? mine.map((t) => photoTag(it, t, { onRemove: () => changeTags("remove", [it.id], [t]) }))
    : [el("span", { className: "muted small" }, it.auto.length ? tr("Още няма потвърдени тагове.") : tr("Няма тагове."))])), () => $("vTag"));
  keepFocus($("vSuggest"), () => {
    $("vSuggest").hidden = !it.auto.length; $("vConfirm").hidden = waiting.length < 2;
    pick = Math.max(0, Math.min(pick, waiting.length - 1));
    const rows = suggestionRows(it, (action, t) => { pick = waiting.indexOf(t); return answer(action); });
    if (rows[pick]) rows[pick].classList.add("now");
    $("vSuggestions").replaceChildren(...rows);
    $("vOther").replaceChildren(...[otherGroup(it)].filter(Boolean));
  }, () => $("viewer"));
}
// The marked suggestion is answered with Y and N, and every one with its buttons. When the last one is answered in "За преглед",
// the next photo comes by itself.
let pick = 0, answering = false;
async function answer(action) {
  const it = open();
  const waiting = pending(it);
  if (answering || !waiting.length) return;
  answering = true;
  const tags = action === "all" ? [] : [waiting[pick]];
  try {
    const n = waiting.length, done = await changeTags(action === "remove" ? "remove" : "confirm", [it.id], tags);
    if (!done) return;
    const last = open() === it && !pending(it).length && state.view === "review";  // the next photo hides what was done
    if (action === "all" || (last && action === "confirm")) {
      toast(tags.length ? tr("Потвърдено: {tag} ({name})", { tag: tags[0], name: it.name }) : plural(n, "Потвърден {n} таг: {name}|Потвърдени {n} тага: {name}", { name: it.name }), { action: tr("Отмени"), run: () => undo(done.undo) });
    }
    if (last) await nextToReview();
  } finally { answering = false; }
}

// ---------------------------------------------------------------- copies of the file
let copiesOf = null;  // the photo whose copies are listed
export async function renderViewerCopies() {
  const it = open();
  if (!it) return;
  if (!it.copies) { $("vCopies").hidden = true; copiesOf = null; return; }
  if (copiesOf !== it.id) { $("vCopies").hidden = false; $("vCopiesText").textContent = ""; }
  let list;
  try { list = await api(`/api/copies?id=${it.id}`); }
  catch (e) {
    if (open() === it) { $("vCopiesText").textContent = tr("Копията не се заредиха. {why}", { why: sentence(e.message) }); $("vCopiesList").replaceChildren(); }
    return;
  }
  if (open() !== it) return;  // moved on meanwhile
  copiesOf = it.id;
  $("vCopies").hidden = !list.length;
  $("vCopiesText").textContent = list.length === 1 ? tr("Същият файл е и тук. Всяко копие има свои тагове.") : tr("Същият файл е на още {n} места. Всяко копие има свои тагове.", { n: number(list.length) });
  keepFocus($("vCopiesList"), () => $("vCopiesList").replaceChildren(...list.map((c) => el("li", {},
    el("button", { type: "button", title: tr("Отвори това копие"), "data-key": `copy:${c.id}`, onclick: () => openCopy(c) }, icon("copy"), el("span", { className: "grow" }, c.path))))), () => $("viewer"));
}

// ---------------------------------------------------------------- kind
const NEXT_KIND = { photo: "document", document: "other", other: "photo" };
export function renderViewerKind() {
  const it = open();
  if (!it) return;
  $("vKind").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.kind === it.kind));
  const mine = it.kind_by === "manual";
  $("vKindBy").textContent = mine ? tr("избран от вас") : tr("познат автоматично");
  $("vKindAuto").hidden = !mine;
}

// ---------------------------------------------------------------- text read from the photo
// "Photo and text" stays on from photo to photo and applies to the photos that have text.
// Among the documents it is on from the start, and is remembered apart.
const modeKey = () => (state.kind === "document" ? "docModeDocuments" : "docMode");
const savedMode = () => (store.get(modeKey()) || (state.kind === "document" ? "1" : "0")) === "1";
let docMode = false, textOpen = true;  // read again for every opened photo
if (store.get("textWidth")) $("viewer").style.setProperty("--textw", store.get("textWidth"));
const edit = { id: null, saved: "", box: null };  // the text being edited
export const textDirty = () => !!edit.box && edit.box.isConnected && edit.box.value !== edit.saved;
async function leaveText() {
  if (!textDirty()) return true;
  const answer = await ask({ title: tr("Текстът не е запазен"), text: tr("Променили сте текста на тази снимка. Да се запази ли?"),
    buttons: [{ label: tr("Остани тук"), value: "stay", kind: "quiet" }, { label: tr("Не запазвай"), value: "drop" }, { label: tr("Запази"), value: "save", kind: "primary", focus: true }] });
  if (answer === "save") return saveText(edit.id);
  return answer === "drop";
}
let read = null;  // the text of the opened photo: { id, text, queued }, when it is known
const docShown = () => $("viewer").classList.contains("doc");
async function setDocMode(on) {
  if (!on && !(await leaveText())) return;
  if (on && read && read.id === open().id && (read.text == null || read.queued)) {  // nothing to put beside the photo
    const make = $("vText").querySelector("button");
    $("vText").scrollIntoView({ block: "nearest" });
    if (make) make.focus({ preventScroll: true });
    return toast(read.queued ? tr("Текстът още се разпознава") : tr("Текстът още не е прочетен"));
  }
  docMode = on; store.set(modeKey(), on ? "1" : "0");
  if (open()) renderViewerText();
}
async function saveText(id) {
  const text = edit.box.value;
  try {
    await api(`/api/text/${id}`, { text, reviewed: true });  // saving means the text is checked
    edit.saved = text;
    toast(tr("Текстът е запазен"));
    pollSoon(3500);  // text tags follow
    return true;
  } catch (e) { fail(e); return false; }
}
function highlight(box, text) {
  // the server knows the Bulgarian endings and sends the same expressions it searched with
  if (!state.marks.length) { box.append(text); return false; }
  const re = new RegExp(`(${state.marks.join("|")})`, "giu");
  const parts = text.split(re);
  box.append(...parts.map((part, i) => (i % 2 ? el("mark", {}, part) : part)));
  return parts.length > 1;
}
// Where in the text the search found something, in the units of a string of JavaScript; the server counts letters.
function foundIn(it, text) {
  if (!it.why?.at) return null;
  const letters = [...text], [from, to] = it.why.at, start = letters.slice(0, from).join("").length;
  return [start, start + letters.slice(from, to).join("").length];
}
function scrollToFound(top) {
  if (!showFound) return;
  showFound = false;
  const panel = document.querySelector(".vpanel");
  panel.scrollTop += top - panel.getBoundingClientRect().top - panel.clientHeight / 3;
}
const METHOD = { tesseract: "Tesseract", ppocr: tr("прочетен от програмата"), manual: tr("написан на ръка") };
function origin(t) {
  const m = t.meta || {};
  if (!t.file) return el("p", { className: "muted small" }, tr("Прочетен с {reader}.", { reader: t.reader.startsWith("ppocr") ? "PP-OCR" : "Tesseract" }));
  const parts = [METHOD[m.method] || m.method || tr("от файл"), m.extracted_by, m.edited === "true" && tr("поправен")].filter(Boolean).join(", ");
  return el("p", { className: "muted small", title: t.file }, parts[0].toUpperCase() + parts.slice(1), m.review === "true" && [". ", el("span", { className: "badge" }, tr("За проверка"))]);
}
export async function renderViewerText() {
  const it = open(), box = $("vText");
  if (!it) return box.replaceChildren();
  let t;
  try { t = await api(`/api/text/${it.id}`); }
  catch (e) {
    if (open() === it && !textDirty()) box.replaceChildren(el("h3", {}, tr("Текст от снимката")), note(tr("Текстът не се зареди. {why}", { why: sentence(e.message) }), "err"), btn({ label: tr("Опитай пак"), small: true, onclick: renderViewerText }));
    return;
  }
  if (open() !== it) return;  // moved on meanwhile
  read = { id: it.id, text: t.text, queued: t.queued };
  const doc = docMode && t.text != null && !t.queued;
  $("viewer").classList.toggle("doc", doc); $("vDoc").setAttribute("aria-pressed", doc);
  if (doc) return renderEditor(box, it, t);
  const readIt = (label) => btn({ label, icon: "scan-text", small: true, title: tr("Прочети текста на тази снимка"),
    onclick: async (e) => { e.currentTarget.disabled = true; await requestOcr([it.id]); renderViewerText(); } });
  // a text from a .md file is checked or corrected; reading again would change nothing, so no button
  const again = ocrInfo.available && !t.file ? readIt(tr("Прочети отново")) : null;
  const say = (text) => el("p", { className: "muted small" }, text);
  if (!t.text || t.queued) {
    box.replaceChildren(el("h3", {}, tr("Текст от снимката")), ...(t.queued ? [say(tr("Текстът се разпознава..."))]
      : t.text === "" ? [say(tr("Не е открит текст.")), again && el("div", { className: "row" }, again)]
        : ocrInfo.available ? [say(tr("Текстът още не е прочетен. Прочетеният текст се търси.")), el("div", { className: "row" }, readIt(tr("Разпознай текста")))]
          : [say(ocrInfo.message || tr("Разпознаването на текст не е налично."))]).filter(Boolean));
    return;
  }
  const words = el("div", { className: "vtext" });
  const [from, to] = foundIn(it, t.text) || [0, 0], piece = el("span", { className: it.why?.how === "meaning" ? "piece" : "" });
  const found = [highlight(words, t.text.slice(0, from)), highlight(piece, t.text.slice(from, to)), words.append(piece) || highlight(words, t.text.slice(to))].some(Boolean) || to > 0;
  const copy = async () => { try { await navigator.clipboard.writeText(t.text); toast(tr("Текстът е копиран")); } catch (e) { toast(tr("Копирането не успя")); } };
  const body = el("div", { className: "stack" }, origin(t), words, el("div", { className: "row" },
    btn({ label: tr("Редактирай"), icon: "pencil", small: true, title: tr("Снимката и текстът един до друг (D)"), onclick: () => setDocMode(true) }),
    btn({ label: tr("Копирай"), icon: "copy", small: true, onclick: copy }), again));
  const d = el("details", { open: textOpen || found }, el("summary", {}, el("h3", {}, tr("Текст от снимката"))), body);
  d.ontoggle = () => { textOpen = d.open; };
  box.replaceChildren(d);
  if (to && d.open) scrollToFound(piece.getBoundingClientRect().top);
}
function renderEditor(box, it, t) {
  const same = edit.id === it.id && textDirty(), focused = document.activeElement === edit.box;
  const area = el("textarea", { className: "field vedit", spellcheck: true, lang: "bg", "aria-label": tr("Текст от снимката") });
  area.value = same ? edit.box.value : t.text;
  const at = same ? [edit.box.selectionStart, edit.box.selectionEnd] : [0, 0];
  Object.assign(edit, { id: it.id, saved: same ? edit.saved : t.text, box: area });
  const dirty = el("span", { className: "badge small", role: "status" });
  const undo = btn({ label: tr("Върни"), icon: "undo-2", title: tr("Връща последно запазения текст"), onclick: () => { area.value = edit.saved; mark(); area.focus(); } });
  const save = btn({ label: tr("Запази"), kind: "primary", title: tr("Запазва и маха отметката за проверка (Ctrl+S)"),
    onclick: async () => { save.disabled = true; if (await saveText(it.id)) renderViewerText(); else save.disabled = false; } });
  const mark = () => { const d = area.value !== edit.saved; dirty.textContent = d ? tr("Незапазени промени") : ""; undo.disabled = !d; grow(area); };
  area.oninput = mark; mark();
  area.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.code === "KeyS") { e.preventDefault(); save.click(); } });
  // checking by Opus: only on request, because it sends the document out and costs a lot
  const job = t.verify || {}, running = job.state === "running";
  const opus = t.can_verify && btn({ label: running ? tr("Opus проверява...") : tr("Провери с Opus"), icon: running ? "loader-circle" : "sparkles", disabled: running,
    title: tr("Claude Opus сравнява текста със снимката и поправя грешките"), onclick: () => startVerify(it, t, area) });
  if (running) watchVerify(it.id);
  const recent = job.state && !running && job.finished > Date.now() / 1000 - 600;
  box.replaceChildren(el("div", { className: "row" }, el("h3", { className: "grow" }, tr("Текст от снимката")), dirty), origin(t), area,
    ...(recent ? [note(job.message, job.state === "error" ? "err" : "")] : []),
    el("div", { className: "row" }, save, undo, opus, t.previous && !running && btn({ label: tr("Размени с текста отпреди Opus"), icon: "history", onclick: async () => {
      if (area.value !== edit.saved) return toast(tr("Първо запазете текста"));
      try { await api(`/api/text-previous/${it.id}`, {}); toast(tr("Текстовете са разменени. Още едно натискане ги връща.")); renderViewerText(); } catch (e) { fail(e); }
    } })));
  grow(area);
  const found = foundIn(it, t.text);
  if (found) scrollToFound(area.getBoundingClientRect().top + area.offsetHeight * found[0] / t.text.length);  // about there: a field does not say where its lines are
  if (focused) { area.focus({ preventScroll: true }); area.setSelectionRange(...at); }
}
// the field is as high as its text (field-sizing in gallery.css); this is for browsers that do not know it
function grow(area) {
  if (CSS.supports("field-sizing", "content") || !area.isConnected) return;
  const panel = document.querySelector(".vpanel"), at = panel.scrollTop;
  area.style.height = "auto"; area.style.height = `${area.scrollHeight + 2}px`;
  panel.scrollTop = at;
}
new ResizeObserver(() => { if (edit.box) grow(edit.box); }).observe(document.querySelector(".vpanel"));
async function startVerify(it, t, area) {
  if (area.value !== edit.saved) return toast(tr("Първо запазете текста"));
  const yes = await ask({ title: tr("Да се провери ли текстът с Opus?"),
    text: tr("Снимката и текстът ѝ ще се изпратят на Claude, извън този компютър. Проверката харчи от лимита на Claude Code. Поправките се записват направо в текста."),
    buttons: [{ label: tr("Отказ"), value: false, kind: "quiet", focus: true }, { label: tr("Изпрати и провери"), value: true, kind: "primary" }] });
  if (!yes) return;
  try {
    if (!t.file) await api(`/api/text/${it.id}`, { text: area.value, reviewed: false });  // Opus works on the .md file
    await api(`/api/verify/${it.id}`, {});
    toast(tr("Opus проверява текста във фон. Може да разглеждате други снимки."), { ms: 4000 });
    watchVerify(it.id); renderViewerText();
  } catch (e) { fail(e); }
}
// follow a running check; when it ends, show the new text if that photo is still open
const verifying = new Map();
function watchVerify(id) {
  if (verifying.has(id)) return;
  verifying.set(id, setInterval(async () => {
    let t; try { t = await api(`/api/text/${id}`); } catch (e) { return; }
    if (t.verify && t.verify.state === "running") return;
    clearInterval(verifying.get(id)); verifying.delete(id);
    toast(t.verify ? t.verify.message : tr("Проверката приключи"), { ms: 5000 });
    if (open() && open().id === id && !textDirty()) renderViewerText();
  }, 4000));
}
window.addEventListener("beforeunload", (e) => { if (textDirty()) { e.preventDefault(); e.returnValue = ""; } });

// the border between the photo and the text: dragged, or moved with the arrows
{
  const grip = $("vGrip");
  let dragging = false;
  const set = (w) => $("viewer").style.setProperty("--textw", `${Math.min(window.innerWidth - 320, Math.max(320, w))}px`);
  const keep = () => store.set("textWidth", $("viewer").style.getPropertyValue("--textw"));
  grip.addEventListener("pointerdown", (e) => { dragging = true; grip.setPointerCapture(e.pointerId); grip.classList.add("dragging"); });
  grip.addEventListener("pointermove", (e) => { if (dragging) set(window.innerWidth - e.clientX); });
  grip.addEventListener("pointerup", () => { dragging = false; grip.classList.remove("dragging"); keep(); });
  grip.addEventListener("keydown", (e) => {
    const d = { ArrowLeft: 40, ArrowRight: -40 }[e.key];
    if (d) { e.preventDefault(); e.stopPropagation(); set(document.querySelector(".vpanel").offsetWidth + d); keep(); }
  });
}

// ---------------------------------------------------------------- zoom
// 100% = the photo fits the screen; up to 10x. The full-size file is shown, so zooming stays sharp.
const zoom = { s: 1, x: 0, y: 0 };
const ZOOM_MAX = 10;
function applyZoom() {
  const img = $("vImg");
  img.style.transform = zoom.s === 1 ? "" : `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.s})`;
  img.classList.toggle("zoomed", zoom.s > 1);
  $("vZoomLevel").textContent = `${Math.round(zoom.s * 100)}%`;
  $("vZoomOut").disabled = zoom.s <= 1;
  $("vZoomIn").disabled = zoom.s >= ZOOM_MAX;
}
function resetZoom() { Object.assign(zoom, { s: 1, x: 0, y: 0 }); applyZoom(); }
// zoom keeping the point (px, py) on screen still; by default the centre of the stage
function zoomBy(k, px, py) {
  const stage = $("stage").getBoundingClientRect();
  const s = Math.min(ZOOM_MAX, Math.max(1, zoom.s * k));
  if (s === 1) return resetZoom();
  k = s / zoom.s;
  // the photo sits in the middle of the stage, moved by (x, y); computed, not measured,
  // because the rectangle is still animating during fast wheel turns
  const cx = stage.left + stage.width / 2, cy = stage.top + stage.height / 2;
  if (px === undefined) { px = cx; py = cy; }
  zoom.x += (1 - k) * (px - (cx + zoom.x));
  zoom.y += (1 - k) * (py - (cy + zoom.y));
  zoom.s = s;
  pan(0, 0);
}
function pan(dx, dy) {  // keeps some of the photo on screen
  const img = $("vImg"), stage = $("stage");
  const mx = Math.max(0, (img.offsetWidth * zoom.s - stage.clientWidth) / 2 + 40), my = Math.max(0, (img.offsetHeight * zoom.s - stage.clientHeight) / 2 + 40);
  zoom.x = Math.min(mx, Math.max(-mx, zoom.x + dx));
  zoom.y = Math.min(my, Math.max(-my, zoom.y + dy));
  applyZoom();
}
{
  const img = $("vImg");
  img.addEventListener("wheel", (e) => { e.preventDefault(); zoomBy(Math.exp(-e.deltaY * (e.deltaMode ? 0.05 : 0.0015)), e.clientX, e.clientY); }, { passive: false });
  img.addEventListener("dblclick", (e) => { if (zoom.s > 1) resetZoom(); else zoomBy(2.5, e.clientX, e.clientY); });
  // drag to move a zoomed photo (mouse, pen or one finger)
  let drag = null;
  img.addEventListener("pointerdown", (e) => {
    if (zoom.s === 1 || e.button !== 0) return;
    drag = { id: e.pointerId, x: e.clientX - zoom.x, y: e.clientY - zoom.y };
    img.setPointerCapture(e.pointerId); img.classList.add("dragging");
  });
  img.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    pan(e.clientX - drag.x - zoom.x, e.clientY - drag.y - zoom.y);
  });
  const end = () => { drag = null; img.classList.remove("dragging"); };
  img.addEventListener("pointerup", end);
  img.addEventListener("pointercancel", end);
}

// ---------------------------------------------------------------- wiring
$("vZoomIn").onclick = () => zoomBy(1.5);
$("vZoomOut").onclick = () => zoomBy(1 / 1.5);
$("vZoomLevel").onclick = resetZoom;
$("vRotL").onclick = () => rotate([open().id], -90);
$("vRotR").onclick = () => rotate([open().id], 90);
$("vDoc").onclick = () => setDocMode(!docShown());
$("vClose").onclick = closeViewer;
$("vLike").onclick = async () => { const it = open(); await closeViewer(); if (!open()) showSimilar(it); };
$("vKind").addEventListener("click", (e) => { const b = e.target.closest("[data-kind]"); if (b) changeKind([open().id], b.dataset.kind); });
$("vKindAuto").onclick = () => { $("viewer").focus(); changeKind([open().id], "auto"); };
$("vPrev").onclick = () => step(-1);
$("vNext").onclick = () => step(1);
$("vConfirm").onclick = () => answer("all");
$("vTag").addEventListener("keydown", async (e) => {
  if (e.key !== "Enter") return;
  const tags = splitTags(e.target.value);
  if (tags.length && await changeTags("add", [open().id], tags)) e.target.value = "";
});
$("stage").addEventListener("click", (e) => { if (e.target === $("stage")) closeViewer(); });

export function viewerKey(e) {
  const field = e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA";
  const typing = field && (e.target.value || e.target.tagName === "TEXTAREA");
  const plain = !e.ctrlKey && !e.metaKey && !e.altKey;
  const run = (f) => { e.preventDefault(); f(); };
  if (e.key === "Escape") {
    e.preventDefault();  // or the same press also closes the question that it opens
    if (field) { e.target.blur(); $("viewer").focus(); } else if (zoom.s > 1) resetZoom(); else closeViewer();
  } else if (!field && plain && e.shiftKey && e.key.startsWith("Arrow") && zoom.s > 1) {
    const [x, y] = { ArrowLeft: [80, 0], ArrowRight: [-80, 0], ArrowUp: [0, 80], ArrowDown: [0, -80] }[e.key]; run(() => pan(x, y));
  } else if (!typing && plain && e.key === "ArrowRight") step(1);
  else if (!typing && plain && e.key === "ArrowLeft") step(-1);
  else if (field || !plain) return;
  else if (e.code === "KeyD") run(() => setDocMode(!docShown()));
  else if (e.code === "KeyK") run(() => changeKind([open().id], NEXT_KIND[open().kind]));
  else if (e.code === "KeyR") run(() => rotate([open().id], e.shiftKey ? -90 : 90));
  else if (e.code === "KeyC") run(() => answer("all"));
  else if (e.code === "KeyY") run(() => answer("confirm"));
  else if (e.code === "KeyN") run(() => answer("remove"));
  else if (!e.shiftKey && (e.key === "ArrowDown" || e.key === "ArrowUp") && pending(open()).length > 1) run(() => { pick += e.key === "ArrowDown" ? 1 : -1; renderViewerTags(); });
  else if (e.key === "+" || e.key === "=") run(() => zoomBy(1.5));
  else if (e.key === "-" || e.key === "_") run(() => zoomBy(1 / 1.5));
  else if (e.key === "0") run(resetZoom);
}
