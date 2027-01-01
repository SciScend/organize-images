// The gallery screen: list of photos, views, tags and folders at the side, selected photos.
import { $, allButton, api, btn, busy, bytesText, chanceText, dialog, el, emptyState, fail, icon, isLow, keepFocus, nameOf, needle, note, number, percent, photos, plural, quoted, sentence, session, shortPlace, sourceText, splitTags, tag, toast, tr } from "/static/ui.js";
import { inThisLanguage } from "/static/lang.js";
import { openViewer, renderViewer, renderViewerCopies, renderViewerKind, renderViewerTags, showInViewer, textDirty } from "/static/viewer.js";
import { downloadText, finding, poll, pollSoon, searchInfo } from "/static/status.js";

const PAGE = 200, BIG_PAGE = 1000;
const TAGS_ON_CARD = 5;
export const state = {
  items: [], byId: new Map(), total: 0, loading: false, done: false, failed: false, reqId: 0, listId: 0,
  view: "", kind: "", selected: new Map(), lastClicked: null, viewIndex: -1, tags: [], folders: null, counts: {}, marks: [],
  screen: "",   // "tags" while the tags are put in order (tags.js) over the photos
  suggest: "",  // the tag of the review by tag
  chance: "",   // which suggestions the review shows: all, the "sure" ones, or the ones to "check"
  like: null,   // the photo whose similar ones are shown
  before: null, // the list that was there before the similar ones: { view, kind, q, id }
  guest: null,  // an opened copy of a photo that is not in the list itself; viewIndex stays on the photo in the list
  news: null,   // how much the search for duplicates had found when the list was loaded
  coming: false,       // a new list was asked for, and what is on the page is still the old one
  how: "meaning",      // how to search a description: "meaning", or "exact" for the words themselves
  found: {},           // what the server says about the search: { mode, sure, without, ready, corrected }
  touched: new Set(),  // photos changed since the list was loaded; they may not be in it any more
};
let typing;                  // the pause before what is written is searched
const cards = new Map();     // photo id -> its element, only for the photos near the visible part
const expanded = new Set();  // photos that show all their tags
const VIEWS = { "": tr("Всичко"), untagged: tr("Без тагове"), review: tr("За преглед"), check_text: tr("Текст за проверка"), duplicates: tr("Дублирани") };
const KIND = { photo: tr("Снимки"), document: tr("Документи"), other: tr("Други") };
// what a list is called over the photos and in "back to": "Други", "Без тагове", "Други - без тагове"
const listName = ({ view, kind }) => (!kind ? VIEWS[view] : !view ? KIND[kind] : `${KIND[kind]} - ${VIEWS[view].toLowerCase()}`);
const NONE_OF_KIND = { photo: ["image", tr("Тук няма обикновени снимки")], document: ["file-text", tr("Тук няма документи")],
  other: ["shapes", tr("Тук няма други изображения"), `${tr("Тук идват картички, плакати, карти, схеми и екрани с малко текст.")} `] };

// Where the two groups of a search by meaning meet: before it are the sure photos, after it the near ones. 0 when there is one group.
const meet = () => (state.found.sure < state.total ? state.found.sure || 0 : 0);
const CHANCE = { sure: tr("Сигурни"), check: tr("За проверка") };
const NONE_LEFT = { "": tr("Няма предложения за преглед"), sure: tr("Няма сигурни предложения"), check: tr("Няма предложения за проверка") };
export const group = () => (state.view === "review" && !state.suggest && !state.like ? state.chance : "");
// the suggestions that wait here: in a group of the review only its own ones are seen, answered and confirmed
export const pending = (it) => (group() ? it.auto.filter((t) => it.info[t].sure === (group() === "sure")) : it.auto);
const roomy = () => state.view === "review" && !state.suggest;  // big cards with every suggestion

// ---------------------------------------------------------------- list
function query() {
  const p = new URLSearchParams({ q: $("q").value, sort: $("sort").value });
  if (!state.like && !state.suggest) p.set("mode", state.how);  // these two are lists of their own
  if (state.view) p.set(state.view, "1");
  if (group()) p.set("chance", group());
  if (state.suggest) p.set("suggest", state.suggest);
  if (state.like) p.set("like", state.like.id);
  if (state.kind) p.set("kind", state.kind);
  return p;
}
function forget() {
  Object.assign(state, { items: [], byId: new Map(), total: 0, done: false, failed: false, lastClicked: null, touched: new Set(), found: {} });
  expanded.clear(); clearGrid(); $("scroll").scrollTop = 0; $("searchNotes").replaceChildren();
}
// stay: the old photos are seen until the new ones come, so that the page does not blink at every letter
export async function reload({ stay = false } = {}) {
  clearTimeout(typing);
  state.listId++; state.coming = true;
  if (state.suggest) { state.selected.clear(); $("decide").hidden = true; }  // its words are for the photos of the old list
  $("qClear").hidden = !$("q").value;
  keepList();
  let waiting;
  if (stay) $("grid").inert = $("selAll").disabled = $("startReview").disabled = true;
  else { forget(); $("empty").hidden = true; waiting = setTimeout(skeleton, 150); }
  renderTagList();
  try { await loadMore(true); } finally { clearTimeout(waiting); }
  if (state.suggest) await selectAll();  // every photo is a "yes" until its mark is taken away
}
function skeleton() {
  $("grid").style.setProperty("--columns", measure());
  $("grid").replaceChildren(el("div", { className: "rows", "aria-hidden": "true" }, Array.from({ length: 18 }, () => el("div", { className: "card" }, el("div", { className: "ph skeleton" })))));
}
export async function loadMore(fresh = false, limit = PAGE) {
  if (!fresh && (state.loading || state.done)) return;
  state.loading = true; state.failed = false;
  const id = ++state.reqId;
  try {
    let data, news, at = fresh ? 0 : Math.max(0, state.items.length - state.touched.size);
    do {  // a reviewed photo leaves the list on the server, so the rest moves up; ask from earlier and skip the known ones
      const p = query(); p.set("offset", at); p.set("limit", limit);
      if (!fresh && state.found.order) p.set("order", state.found.order);
      data = await api("/api/images?" + p);
      if (id !== state.reqId) return;  // a newer search superseded this one
      if (!fresh && state.found.order && data.order !== state.found.order) return reload();  // the server does not have this order any more
      news = fresh ? data.items : data.items.filter((it) => !state.byId.has(it.id));
      at += data.items.length;
    } while (!news.length && data.items.length && at < data.total);
    if (fresh) {
      forget(); newList();
      state.marks = data.marks; state.news = data.news; state.total = data.total;
      state.found = { mode: data.mode, sure: data.sure, order: data.order, without: data.without, ready: data.ready, corrected: data.corrected };
      if (data.without === "loading") waitForModels(state.listId);
    }
    for (const it of news) {
      it.index = state.items.length;
      state.items.push(it); state.byId.set(it.id, it);
      if (state.selected.has(it.id)) state.selected.set(it.id, it);
    }
    state.done = !data.items.length || at >= data.total;
    state.total = state.done ? state.items.length : Math.max(data.total, state.items.length);
    layOut();
    if (fresh) makeCurrent(0);
    $("sentinel").replaceChildren();
    if (fresh) renderNotes();
    renderCount(); syncSelection();
  } catch (e) {
    if (id !== state.reqId) return;
    if (fresh) { forget(); newList(); }
    state.failed = true;
    const again = btn({ label: tr("Опитай пак"), icon: "refresh-cw", onclick: () => (fresh ? reload() : loadMore()) });
    if (fresh) {
      $("count").textContent = ""; $("startReview").hidden = $("selAll").disabled = true; syncSelection();
      showEmpty({ icon: "unplug", title: tr("Снимките не се заредиха"), text: sentence(e.message), actions: [again] });
    } else $("sentinel").replaceChildren(again);
  } finally { if (id === state.reqId) state.loading = false; }
  if (!state.done && !state.failed && sentinelNear()) loadMore();  // the page is not full yet
}
function newList() { state.coming = false; $("grid").inert = $("startReview").disabled = false; }
const sentinelNear = () => $("sentinel").getBoundingClientRect().top < window.innerHeight + 600;
new IntersectionObserver((es) => { if (es[0].isIntersecting && state.items.length && !state.failed) loadMore(); },
  { root: $("scroll"), rootMargin: "900px" }).observe($("sentinel"));

function showEmpty(what) { $("empty").replaceChildren(...emptyState(what)); $("empty").hidden = false; }
export function renderCount() {
  renderTitle();
  $("count").textContent = countText();
  $("selAll").disabled = !state.total;
  $("startReview").hidden = state.view !== "review" || !state.total || !!state.suggest;
  if (state.total) { $("empty").hidden = true; return; }
  const q = $("q").value.trim(), kind = state.kind && `"${KIND[state.kind]}"`;
  const only = kind && !q ? `${tr("Търси се само в {where}.", { where: kind })} ` : "";  // the choice of a kind is easy to forget
  const clear = btn({ label: tr("Изчисти търсенето"), icon: "x", onclick: () => search("") });
  const kinds = btn({ label: tr("Покажи всички видове"), icon: "images", onclick: () => setKind("") });
  const all = btn({ label: q ? tr("Търси във всички снимки") : tr("Покажи всички снимки"), icon: "images", onclick: () => { chooseKind(""); setView(""); } });
  const others = btn({ label: tr("Покажи всички предложения"), icon: "list-checks", onclick: () => setChance("") });
  const actions = [group() && others, kind && kinds, all].filter(Boolean);
  const inside = [state.view && VIEWS[state.view], group() && CHANCE[group()], state.kind && KIND[state.kind]].filter(Boolean).map((x) => `"${x}"`).join(` ${tr("и")} `);
  if (state.like && !q && !state.kind) showEmpty({ icon: "images", title: tr("Няма подобни снимки"), text: tr("Сравняват се само снимките, които програмата вече е разгледала."),
    actions: [btn({ label: backText(), icon: "arrow-left", onclick: endSimilar })] });
  else if (q) showEmpty({ icon: "search", title: tr("Няма снимки за {words}", { words: quoted(q) }),
    text: inside ? tr("Търси се само в {where}.", { where: inside }) : tr("Опитайте с по-кратка дума или с друг таг."), actions: inside ? [clear, all] : [clear] });
  else if (state.view === "untagged") showEmpty({ icon: "tag", title: kind ? tr("Няма {kind} без тагове", { kind }) : tr("Всички снимки имат тагове"), text: only, actions });
  else if (state.view === "review") showEmpty({ icon: "list-checks", title: kind && !group() ? tr("Няма {kind} за преглед", { kind }) : NONE_LEFT[group()], text: only + tr("Новите предложения ще се появят тук."), actions });
  else if (state.view === "check_text") showEmpty({ icon: "file-text", title: kind ? tr("Няма {kind} с текст за проверка", { kind }) : tr("Няма текст за проверка"), text: only + tr("Тук идват текстовете, които са отбелязани за проверка."), actions });
  else if (state.view === "duplicates") showEmpty({ icon: "copy", title: kind ? tr("Няма дублирани {kind}", { kind }) : tr("Няма дублирани файлове"),
    text: only + (finding() ? tr("Файловете още се сравняват. Каквото се намери, ще се появи тук.") : tr("Тук идват файловете с напълно еднакво съдържание, които са на повече от едно място в отворените папки.")), actions });
  else if (state.kind) showEmpty({ icon: NONE_OF_KIND[state.kind][0], title: NONE_OF_KIND[state.kind][1],
    text: (NONE_OF_KIND[state.kind][2] || "") + tr("Видът се познава автоматично, а от отворената снимка се сменя ръчно."), actions: [kinds] });
  else showEmpty({ icon: "images", title: several() ? tr("В папките няма снимки") : tr("В папката няма снимки"), text: tr("Сложете снимки там и пресканирайте, или отворете друга папка."),
    actions: [btn({ label: tr("Пресканирай"), icon: "refresh-cw", onclick: () => $("rescan").click() }), btn({ label: tr("Управление на папките"), icon: "folder-open", onclick: changeFolder })] });
}
function renderTitle() {
  const h = $("viewTitle"), like = !!state.like;
  h.textContent = like ? tr("Подобни на {name}", { name: state.like.name }) : listName(state);
  h.title = like ? h.textContent : "";  // a long name is cut
  h.parentNode.classList.toggle("like", like);
  $("likeStop").hidden = !like;
  const { mode } = state.found;
  $("chance").hidden = state.view !== "review" || like || !!state.suggest;
  $("chance").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.chance === state.chance));
  $("searchMode").hidden = !mode || like || !!state.suggest || state.view === "duplicates";
  $("searchMode").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.how === state.how));
  $("sort").hidden = like || mode === "meaning";  // the nearest is first
  if (like) { $("likeStop").title = `${backText()} (Esc)`; $("likeStop").setAttribute("aria-label", backText()); }
}

// ---------------------------------------------------------------- search by meaning
function countText() {
  const { mode, sure, without, ready } = state.found;
  if (mode !== "meaning") return photos(state.total);
  const near = state.total - sure;
  // in the review "sure" is said of the tags
  const first = state.view === "review" ? plural(sure, "{n} намерена|{n} намерени") : plural(sure, "{n} сигурна|{n} сигурни");
  const said = [[sure && first, near && plural(near, "{n} близка|{n} близки")].filter(Boolean).join(", ") || photos(0)];
  if (without === "loading") said.push(tr("Още се търси по смисъл"));
  else if (!without && ready.done < ready.total) said.push(tr("Още се подготвят {n} от {total} текста", { n: number(ready.total - ready.done), total: number(ready.total) }));
  return said.join(". ");
}
// The models for the search that are not there: words about them and a button. Null when all of them are.
function modelsNote() {
  const { models = [], download } = searchInfo, needed = models.filter((m) => m.key !== "reader" && m.state !== "ready");
  const size = needed.reduce((sum, m) => sum + m.size, 0), bad = needed.find((m) => m.state === "error");
  if (!needed.length) return null;
  const get = btn({ label: bad ? tr("Опитай пак") : tr("Изтегли"), icon: bad ? "refresh-cw" : "download", small: true, "data-key": "models:",
    onclick: () => busy(get, tr("Момент..."), async () => { await api("/api/models/download", {}); await poll(); }) });
  if (download) {
    const bar = el("span", { className: "progress" }, el("i"));
    bar.firstChild.style.width = `${Math.min(100, (100 * download.done) / (download.total || 1))}%`;
    return note([`${downloadText(download)} ${tr("Дотогава се търси по думи.")}`, bar], "", "download");
  }
  if (needed.some((m) => m.state === "loading")) return null;
  const box = note(bad ? `${tr("Търси се само по думи.")} ${sentence(bad.message)}`
    : `${tr("Търси се само по думи.")} ${tr("За търсене по смисъл трябва да се изтеглят модели ({size}, веднъж). После всичко става на този компютър.", { size: bytesText(size) })}`, bad ? "warn" : "");
  box.lastChild.classList.add("grow"); box.append(get);
  return box;
}
function renderNotes() {
  const { mode, sure, without, corrected = [] } = state.found, notes = [];
  if (mode === "meaning") {
    if (without === "model") notes.push(modelsNote());
    if (without === "failed") notes.push(note(tr("Търсенето по смисъл не успя този път. Показано е намереното по думи."), "warn"));
    const said = corrected.map(([wrong, right]) => tr('Няма снимки с "{wrong}". Показани са тези с "{right}".', { wrong, right }));
    if (!sure && state.total) said.push(tr("Няма сигурен резултат. Това е най-близкото:"));
    if (said.length) notes.push(note(said.join(" ")));
  }
  keepFocus($("searchNotes"), () => $("searchNotes").replaceChildren(...notes.filter(Boolean)));
}
// After the state of the background work was asked. When what was missing has come, the same is searched again.
export function searchChanged(texts) {
  const { mode, ready } = state.found;
  if (mode !== "meaning" || state.coming) return;
  if (ready.done !== texts.done || ready.total !== texts.total) { state.found.ready = texts; renderCount(); }
  if (state.found.without !== "model") return;
  if (searchInfo.models.every((m) => m.key === "reader" || m.state === "ready")) return searchAgain(state.listId);
  renderNotes();
}
// These were the results by words only. They are changed by themselves only while nobody works with them.
async function waitForModels(list) {
  for (let now = "loading"; now === "loading";) {
    await new Promise((r) => setTimeout(r, 500));
    if (state.listId !== list) return;
    try { now = (await api("/api/search/ready", {})).without; } catch (e) { return; }
  }
  if (state.listId === list) await searchAgain(list);
}
async function searchAgain(list) {
  const working = state.viewIndex >= 0 || state.selected.size || state.screen || $("scroll").scrollTop > 0;
  if (state.listId !== list) return;
  if (!working) return reload({ stay: true });
  state.found.without = "";
  const box = note(tr("Вече може да се търси и по смисъл."));
  box.lastChild.classList.add("grow"); box.append(btn({ label: tr("Потърси пак"), icon: "search", small: true, onclick: () => reload() }));
  $("searchNotes").replaceChildren(box); renderCount();
}
let readyAsked = -1e9;  // when the models were asked for, while somebody types
function getReady() {
  if (state.how !== "meaning" || performance.now() - readyAsked < 60000) return;
  readyAsked = performance.now();
  api("/api/search/ready", {}).catch(() => {});
}

function chooseKind(kind) {
  if (state.kind === kind) return;
  state.kind = kind;
  loadTags().catch(() => {});
}
function setKind(kind) {
  if (state.screen) showScreen("");
  chooseKind(kind);
  renderViews(); closeSide();
  return reload();
}
function setChance(chance) { state.chance = chance; syncSelection(); return reload(); }

// ---------------------------------------------------------------- the similar photos, and back
const listNow = () => ({ view: state.view, kind: state.kind, q: $("q").value, how: state.how, chance: state.chance });
const backText = () => (state.before.q ? tr("Обратно към търсенето") : tr('Обратно към "{view}"', { view: listName(state.before) }));
export async function showSimilar(it) {
  state.before = state.like ? state.before : { ...listNow(), id: it.id };
  $("q").value = "";
  chooseKind("");
  await setView("", it);
  if (state.like === it && state.items.length) focusPhoto(0);
}
export async function endSimilar() {
  const { view, kind, q, id } = state.before;
  $("q").value = q;
  chooseKind(kind);
  await setView(view);
  const list = state.listId;
  while (!state.byId.has(id) && await loadRest(list));
  if (state.listId === list && state.byId.has(id)) focusPhoto(state.byId.get(id).index);
}

// ---------------------------------------------------------------- the same list after another screen
// Kept until the window is closed, and only for the same folders. A new start shows everything.
function keepList() {
  if (state.folders) session.set("list", JSON.stringify({ ...(state.like ? state.before : listNow()), sort: $("sort").value, folders: state.folders }));
}
export function restoreList() {
  const was = JSON.parse(session.get("list") || "null");
  if (!was || !state.folders || was.folders.join("\n") !== state.folders.join("\n")) return;
  state.view = was.view; state.kind = was.kind; $("q").value = inThisLanguage(was.q); $("sort").value = was.sort; state.how = was.how || "meaning"; state.chance = was.chance || "";
}

// Another screen in the place of the photos. They keep their layout and scroll position behind it.
export function showScreen(name) {
  state.screen = name;
  $("tagPane").hidden = !name; $("photoPane").inert = !!name; $("photoPane").classList.toggle("behind", !!name);
  renderViews();
}
export function setView(view, like = null) {
  if (state.screen) showScreen("");
  state.like = like;
  if (!like) state.before = null;
  if (state.suggest) { state.suggest = ""; state.selected.clear(); syncSelection(); }
  state.view = view;
  renderViews(); closeSide();
  return reload();
}
export function reviewTag(name) {
  state.suggest = name; state.selected.clear();
  renderByTag(); syncSelection();
  return reload();
}
const waitingTags = () => state.tags.filter((t) => t.auto).sort((a, b) => b.auto - a.auto || a.name.localeCompare(b.name));
function renderByTag() {
  const list = waitingTags(), box = $("byTag");
  box.hidden = state.view !== "review" || (!list.length && !state.suggest);
  if (state.suggest && !list.some((t) => t.name === state.suggest)) list.unshift({ name: state.suggest, auto: 0 });
  box.replaceChildren(el("option", { value: "" }, tr("Всички тагове")), ...list.map((t) => el("option", { value: t.name }, `${t.name} (${number(t.auto)})`)));
  box.value = state.suggest;
}
export function search(q) { $("q").value = q; return reload(); }
function renderViews() {
  renderByTag();
  document.querySelectorAll("#kinds button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.kind === state.kind));
  $("viewsHead").textContent = state.kind ? tr('В "{kind}"', { kind: KIND[state.kind] }) : tr("Изгледи");  // the numbers under it are only of this kind
  document.querySelectorAll("#views [data-view]").forEach((b) => b.setAttribute("aria-current", !state.screen && b.dataset.view === state.view));
  $("openTags").setAttribute("aria-current", state.screen === "tags");
  renderTitle();
  document.querySelector("#views [data-view=check_text]").hidden = state.kind === "photo" && state.view !== "check_text" && !state.counts.check_text;
  document.querySelectorAll(":is(#views, #chance) [data-count]").forEach((s) => { const n = state.counts[s.dataset.count]; s.textContent = n == null ? "" : number(n); });
}

// ---------------------------------------------------------------- the grid
// The photos are laid out in blocks of a few rows. Only the blocks near the visible part
// hold elements; the others are empty boxes of the same height. So 10 000 photos scroll like 100.
const ROWS = 4, NEAR = 1200;
// The sure photos of a search and the near ones begin in blocks of their own.
let blocks = [], columns = 0;
const near = new IntersectionObserver((es) => {
  for (const e of es) if (e.target.isConnected) (e.isIntersecting ? fill : drain)(blocks[e.target.dataset.n]);
  const first = blocks.find((b) => b.live);
  if (first && !cardAt(current)) makeCurrent(first.from);  // Tab always finds one photo
}, { root: $("scroll"), rootMargin: `${NEAR}px 0px` });

function measure() {
  const least = roomy() ? 272 : innerWidth <= 640 ? 150 : 196, gap = 16;
  const w = $("grid").clientWidth;
  return Math.max(1, Math.floor((w + gap) / (Math.min(least, w) + gap)));
}
const blockOf = (i) => blocks.find((b) => i < b.to);
function clearGrid() { near.disconnect(); cards.clear(); blocks = []; columns = 0; $("grid").replaceChildren(); }
// makes boxes for the photos that do not have one yet
function layOut() {
  if (!columns) { columns = measure(); $("grid").style.setProperty("--columns", columns); $("grid").classList.toggle("review", roomy()); }
  const border = meet(), last = blocks[blocks.length - 1];
  const end = (from) => Math.min(from + columns * ROWS, from < border ? border : Infinity, state.items.length);
  if (last && end(last.from) > last.to) {  // it had room for more
    const focus = last.box.contains(document.activeElement), live = last.live;
    if (live) drain(last, true);
    last.to = end(last.from); last.box.style.height = `${guess(last)}px`;
    if (live) fill(last);
    if (focus) focusCurrent();
  }
  for (let from; (from = blocks.length ? blocks[blocks.length - 1].to : 0) < state.items.length;) {
    if (from && from === border) $("grid").append(el("div", { className: "nearhead", role: "presentation" }, el("h2", {}, tr("Близки"))));
    const box = el("div", { className: "rows", role: "presentation", "data-n": blocks.length });
    const b = { box, from, to: end(from), live: false };
    blocks.push(b); box.style.height = `${guess(b)}px`;
    $("grid").append(box);
    if (blocks.length < 3) fill(b);  // the first screen appears at once
    near.observe(box);
  }
}
const photosOf = (b) => state.items.slice(b.from, b.to);
function guess(b) {
  const w = $("grid").clientWidth / columns;
  return Math.ceil(photosOf(b).length / columns) * ((roomy() ? w * .75 + 190 : w + 70) + (state.found.mode === "meaning" ? 36 : 0));
}
function fill(b) {
  if (!b || b.live) return;
  b.live = true; b.box.style.height = "";
  b.box.replaceChildren(...photosOf(b).map(card));
}
function drain(b, always) {
  if (!b || !b.live || (!always && b.box.contains(document.activeElement))) return;
  b.live = false; b.box.style.height = `${b.box.offsetHeight}px`;
  photosOf(b).forEach((it) => cards.delete(it.id));
  b.box.replaceChildren();
}
// another width: other rows, with the same photo on top
new ResizeObserver(() => {
  if (!$("grid") || !columns || measure() === columns) return;  // no grid: the program was closed
  const focus = $("grid").contains(document.activeElement) ? current : -1;
  const top = $("scroll").getBoundingClientRect().top, moved = $("scroll").scrollTop > 0;
  const first = state.items.findIndex((it) => cards.get(it.id)?.getBoundingClientRect().bottom > top);
  clearGrid(); layOut(); makeCurrent(Math.max(0, first));
  if (first > 0 && moved) { fill(blockOf(first)); cardAt(first).scrollIntoView({ block: "start" }); }
  if (focus >= 0) { fill(blockOf(focus)); makeCurrent(focus); focusCurrent(); }
}).observe($("grid"));

// ---------------------------------------------------------------- one photo in the grid
// a changed file has another address, so the browser does not show the old one
const version = (it) => `?v=${it.v}${it.rotation ? "&r=" + it.rotation : ""}`;
export const thumbUrl = (it) => `/thumb/${it.id}${version(it)}`;
export const imageUrl = (it) => `/image/${it.id}${version(it)}`;
export const sizeOf = (it) => (it.rotation % 180 ? [it.height, it.width] : [it.width, it.height]);

const copiesText = (it) => plural(it.copies, "{n} копие|{n} копия");
// the objects of the page for one photo: in the list, among the selected ones, and opened from its copy
const same = (id) => new Set([state.byId.get(+id), state.selected.get(+id), state.guest?.id === +id ? state.guest : null].filter(Boolean));
function card(it) {
  const sel = state.selected.has(it.id);
  const [w, h] = sizeOf(it);
  const img = el("img", { loading: "lazy", decoding: "async", alt: "", draggable: false });
  img.onerror = () => img.replaceWith(el("span", { className: "broken" }, icon("image-off"), tr("Файлът не може да се прочете")));
  img.src = thumbUrl(it);
  const open = el("button", { type: "button", className: "open", "data-key": "open:", title: it.path,
    "aria-label": `${it.name}. ${it.copies ? `${copiesText(it)}. ` : ""}${it.tags.length ? tr("Тагове: {tags}", { tags: it.tags.join(", ") }) : tr("Без тагове")}` }, img);
  const check = el("button", { type: "button", className: "check", role: "checkbox", "aria-checked": String(sel), "data-key": "check:",
    title: tr("Избери (Интервал). С Shift избира поредица."), "aria-label": tr("Избери {name}", { name: it.name }) }, icon("check", "s"));
  const fit = el("div", { className: "fit " + (w / h >= (roomy() ? 4 / 3 : 1) ? "wide" : "tall") }, open, check,
    it.copies ? el("span", { className: "copies", "aria-hidden": "true" }, icon("copy", "s"), copiesText(it)) : null);
  fit.style.aspectRatio = `${w} / ${h}`;
  const c = el("div", { className: "card" + (sel ? " sel" : ""), role: "listitem", "aria-posinset": it.index + 1, "aria-setsize": state.total },
    el("div", { className: "ph" }, fit),
    el("div", { className: "meta" }, el("div", { className: "fname", title: it.path }, it.name), state.found.mode === "meaning" && foundPart(it.why), state.suggest ? answerPart(it) : roomy() ? reviewPart(it) : cardTags(it)));
  c.dataset.id = it.id;
  check.onclick = (ev) => toggleSelect(it.index, ev.shiftKey);
  open.onclick = (ev) => {
    if (ev.shiftKey || ev.ctrlKey || ev.metaKey || state.selected.size || state.suggest) toggleSelect(it.index, ev.shiftKey);
    else openViewer(it.index);
  };
  cards.set(it.id, c);
  setTab(c, it.index === current);
  return c;
}
// Why the search found it: a part of the text, the tag or the name with the searched words, or how near the meaning is.
const HOW = { tag: `${tr("таг:")} `, folder: `${tr("папка:")} `, name: `${tr("име:")} `, meaning: `${tr("по смисъл:")} `, look: tr("по вида"), beside: tr("снимано заедно с друг резултат") };
function foundPart(why) {
  if (!why) return null;
  const text = [...why.text], parts = [];  // the server counts letters, and a string in JavaScript may count one letter twice
  let at = 0;
  for (const [a, b] of why.marks) { parts.push(text.slice(at, a).join(""), el("mark", {}, text.slice(a, b).join(""))); at = b; }
  return el("div", { className: "found" }, HOW[why.how] && el("span", { className: "muted" }, HOW[why.how]), ...parts, text.slice(at).join(""));
}
// A suggestion is confirmed by a click; a click on a confirmed one makes it a suggestion again.
export function photoTag(it, t, opts = {}) {
  const suggest = it.auto.includes(t), confirmed = it.confirmed.includes(t);
  return tag(t, { suggest, info: it.info[t], ...opts,
    onMain: suggest || confirmed ? () => changeTags(suggest ? "confirm" : "unconfirm", [it.id], [t]) : null,
    mainTitle: suggest ? tr("Потвърди предложението") : confirmed ? tr("Потвърдено предложение. Клик го връща за преглед") : "" });
}
function cardTags(it) {
  if (!it.tags.length) return null;
  const all = expanded.has(it.id) || it.tags.length <= TAGS_ON_CARD + 1;
  const box = el("div", { className: "tags" }, (all ? it.tags : it.tags.slice(0, TAGS_ON_CARD)).map((t) => photoTag(it, t)));
  if (!all) box.append(el("button", { type: "button", className: "rest", "data-key": "rest:", title: tr("Покажи всички тагове"),
    onclick: () => { expanded.add(it.id); refreshCard(it); } }, tr("още {n}", { n: it.tags.length - TAGS_ON_CARD })));
  return box;
}
// the suggestions of a photo as a list with the two answers; also used in the opened photo
export function suggestionRows(it, answer = (action, t) => changeTags(action, [it.id], [t])) {
  return pending(it).map((t) => {
    const info = it.info[t], pct = percent(info);
    return el("li", {}, el("div", { className: "what" }, el("strong", {}, t),
      pct != null && el("span", { className: "n" + (isLow(info) ? " low" : ""), title: chanceText(info) }, `${pct}%`),
      el("span", { className: "why" }, sourceText(info))),
      btn({ icon: "check", small: true, title: tr("Потвърди: {tag}", { tag: t }), "data-key": `ok:${t}`, onclick: () => answer("confirm", t) }),
      btn({ icon: "x", small: true, title: tr("Отхвърли: {tag}. Няма да се предложи пак за тази снимка", { tag: t }), "data-key": `no:${t}`, onclick: () => answer("remove", t) }));
  });
}
// in a group of the review: that the same photo has suggestions in the other one too
export function otherGroup(it) {
  const n = it.auto.length - pending(it).length;
  return n > 0 && el("p", { className: "muted small" }, group() === "sure" ? tr("Още {n} за проверка", { n: number(n) }) : plural(n, "Още {n} сигурно|Още {n} сигурни"));
}
// in the review by tag: why it is suggested, or that it was answered in the opened photo
function answerPart(it) {
  const info = it.info[state.suggest], pct = percent(info);
  if (!it.auto.includes(state.suggest)) return el("div", { className: "done" }, icon("check", "s"), tr("Прегледана"));
  return el("div", { className: "why" }, pct != null && `${pct}% `, sourceText(info));
}
function reviewPart(it) {
  const mine = it.tags.filter((t) => !it.auto.includes(t)), open = pending(it).length;
  return el("div", {},
    open ? el("ul", { className: "suggestions", "aria-label": tr("Предложения") }, suggestionRows(it)) : el("div", { className: "done" }, icon("check", "s"), tr("Прегледана")),
    open > 1 && btn({ label: group() === "sure" ? tr("Потвърди сигурните") : tr("Потвърди всички"), icon: "check-check", small: true, kind: "all", "data-key": "all:", onclick: () => changeTags("confirm", [it.id], []) }),
    otherGroup(it),
    mine.length ? el("div", { className: "tags" }, mine.map((t) => photoTag(it, t))) : null);
}
function refreshCard(it) {
  const old = cards.get(it.id);
  if (!old || state.byId.get(it.id) !== it) return;
  let fresh;
  keepFocus(old, () => { fresh = card(it); old.replaceWith(fresh); return fresh; }, () => fresh.querySelector(".open"));
}

// ---------------------------------------------------------------- keyboard in the grid
// Tab goes to one photo only; the arrows move between the photos.
let current = 0;
const setTab = (c, on) => c.querySelectorAll("button").forEach((b) => { b.tabIndex = on ? 0 : -1; });
const cardAt = (i) => state.items[i] && cards.get(state.items[i].id);
function makeCurrent(i) {
  const old = cardAt(current), now = cardAt(i);
  if (old && old !== now) setTab(old, false);
  current = i;
  if (now) setTab(now, true);
}
const focusCurrent = () => cardAt(current)?.querySelector(".open").focus({ preventScroll: true });
export function focusPhoto(i) {
  if (columns) fill(blockOf(i));
  const c = cardAt(i);
  if (!c) return $("scroll").focus();
  makeCurrent(i);
  c.scrollIntoView({ block: "nearest" });
  focusCurrent();
}
// The photo in the same column of the row under or over this one; -1 when there is no such row. A shorter row gives its last photo.
function nextRow(i, down) {
  const border = i < meet() ? 0 : meet(), stop = i < meet() ? meet() : state.items.length;  // where the group of the photo begins and ends
  const column = (i - border) % columns, row = i - column + (down ? columns : -columns);
  if (row >= border && row < stop) return Math.min(row + column, stop - 1);
  if (down) return stop < state.items.length ? Math.min(stop + column, state.items.length - 1) : -1;
  return border ? Math.min(border - 1, border - 1 - (border - 1) % columns + column) : -1;
}
$("grid").addEventListener("focusin", (e) => {
  const it = state.byId.get(+e.target.closest(".card")?.dataset.id);
  if (it && it.index !== current) makeCurrent(it.index);
});
$("grid").addEventListener("keydown", async (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const rows = { ArrowDown: true, ArrowUp: false }[e.key];
  let to = rows != null ? nextRow(current, rows) : { ArrowRight: current + 1, ArrowLeft: current - 1, Home: 0, End: state.items.length - 1 }[e.key];
  if (to != null) {
    e.preventDefault();
    if ((rows ? to < 0 || current + columns >= state.items.length : to >= state.items.length) && !state.done) {
      await loadMore();
      if (rows) to = nextRow(current, true);
    }
    if (to >= 0 && to < state.items.length) focusPhoto(to);
  } else if (e.key === " " && e.target.classList.contains("open")) { e.preventDefault(); toggleSelect(current, e.shiftKey); }
});

// ---------------------------------------------------------------- selected photos
function toggleSelect(index, range) {
  const it = state.items[index];
  if (range && state.lastClicked != null) {
    const [a, b] = [Math.min(state.lastClicked, index), Math.max(state.lastClicked, index)];
    for (const x of state.items.slice(a, b + 1)) state.selected.set(x.id, x);
  } else if (!state.selected.delete(it.id)) state.selected.set(it.id, it);
  state.lastClicked = index;
  syncSelection();
}
export function clearSelection() {
  const inside = $("bulk").contains(document.activeElement);
  state.selected.clear(); state.lastClicked = null; syncSelection();
  if (inside) focusPhoto(current);
}
const selectedIds = () => [...state.selected.keys()];
export function syncSelection() {
  for (const [id, c] of cards) {
    const on = state.selected.has(id);
    if (c.classList.contains("sel") === on) continue;
    c.classList.toggle("sel", on); c.querySelector(".check").setAttribute("aria-checked", on);
  }
  const n = state.selected.size;
  $("grid").classList.toggle("selecting", n > 0 || !!state.suggest); $("grid").classList.toggle("answers", !!state.suggest);
  allButton($("selAll"), allSelected(), state.suggest ? tr("Махни отметките") : undefined, meet() ? tr("Избери сигурните") : undefined);
  $("decide").hidden = !state.suggest || !state.items.length;
  if (state.suggest) { $("bulk").hidden = true; return renderDecide(); }
  $("bulk").hidden = !n;
  if (!n) return;
  $("selCount").textContent = plural(n, "{n} избрана|{n} избрани");
  const hidden = selectedIds().filter((id) => !state.byId.has(id));
  $("selHidden").hidden = !hidden.length;
  $("selHidden").replaceChildren(tr("{n} извън този списък", { n: number(hidden.length) }), icon("x", "s"));
  $("selHidden").title = tr("Избрани са при предишно търсене и действията важат и за тях. Клик ги маха от избора.");
  $("selHidden").onclick = () => { hidden.forEach((id) => state.selected.delete(id)); syncSelection(); };
  // the tags of the selected photos, with how many of them have each one
  const count = new Map(), waiting = new Map();
  const add = (m, t) => m.set(t, (m.get(t) || 0) + 1);
  for (const it of state.selected.values()) { it.tags.forEach((t) => add(count, t)); pending(it).forEach((t) => add(waiting, t)); }
  $("bulkConfirm").disabled = !waiting.size;
  const sure = group() === "sure";
  $("bulkConfirm").querySelector(".longer").textContent = ` ${sure ? tr("сигурните") : tr("предложенията")}`;
  $("bulkConfirm").title = sure ? tr("Потвърди сигурните предложения на избраните снимки. Другите остават за преглед") : tr("Потвърди предложенията на избраните снимки");
  const list = [...count].sort((a, b) => b[1] - a[1]).map(([t, k]) => ({ t, k, w: waiting.get(t) }));
  drawTags(list);
  drawAllTags(list);
}
const bulkTag = ({ t, k, w }) => tag(t, { count: k, suggest: w === k,
  ...(w && { onOk: () => changeTags("confirm", selectedIds(), [t]), okTitle: tr("Потвърди предложението на {photos}", { photos: photos(w) }) }),
  onRemove: () => changeTags("remove", selectedIds(), [t]), removeTitle: tr("Махни от {photos}", { photos: photos(k) }) });
// Under the buttons is one line with the most frequent tags, as many as fit. All of them are in a window.
let bulkList = [];
function drawTags(list) {
  bulkList = list;
  const box = $("bulkTags"), more = el("button", { type: "button", className: "rest", "data-key": "rest:", title: tr("Покажи всички тагове на избраните"), onclick: openAllTags });
  keepFocus(box, () => {
    if (!list.length) return box.replaceChildren();
    const first = list.slice(0, 12).map(bulkTag);
    box.replaceChildren(...first, more);
    const rest = () => { const n = list.length - first.length; more.hidden = !n; more.textContent = tr("още {n}", { n: number(n) }); };
    const wraps = () => (more.hidden ? first[first.length - 1] : more).offsetTop >= first[0].offsetTop + first[0].offsetHeight;
    for (rest(); first.length > 1 && wraps(); rest()) first.pop().remove();
  }, () => $("bulkTag"));
}
let bulkWidth = 0;
new ResizeObserver(([e]) => {
  if (Math.round(e.contentRect.width) === bulkWidth || !$("bulkTags")) return;
  bulkWidth = Math.round(e.contentRect.width);
  if (bulkWidth && bulkList.length) drawTags(bulkList);
}).observe($("bulkTags"));
let allTags = null;  // the list in the open window
function openAllTags() {
  allTags = el("div", { className: "tags" });
  dialog({ title: tr("Тагове на избраните"), width: "720px", body: [el("p", { className: "muted small" }, tr("Числото е на колко от избраните снимки е тагът. Махането може да се отмени.")), allTags],
    onclose: () => { allTags = null; $("bulkTags").querySelector(".rest:not([hidden])")?.focus(); } });
  drawAllTags(bulkList);
  allTags.querySelector("button")?.focus();
}
function drawAllTags(list) {
  if (!allTags) return;
  keepFocus(allTags, () => allTags.replaceChildren(...(list.length ? list.map(bulkTag) : [el("p", { className: "muted" }, tr("Избраните снимки нямат тагове."))])),
    () => allTags.closest("dialog").querySelector("button"));
}
// Loads the photos that are not on the page yet, so that "all" means all.
// One more part of the list `list`; false when there is no more, or another list came meanwhile.
async function loadRest(list) {
  if (state.done || state.failed || state.listId !== list) return false;
  if (state.loading) await new Promise((r) => setTimeout(r, 50));
  else await loadMore(false, BIG_PAGE);
  return true;
}
// Among the near photos many are wrong, so "all" are the sure ones when there are such.
const allLoaded = () => state.done || (meet() && state.items.length >= meet());
const allOfThem = () => state.items.slice(0, meet() || undefined);
const allSelected = () => allLoaded() && state.items.length > 0 && allOfThem().every((it) => state.selected.has(it.id));
async function selectAll() {
  const list = state.listId;
  while (!allLoaded() && await loadRest(list));
  if (state.failed || state.listId !== list) return;  // failed, or another search began meanwhile
  for (const it of allOfThem()) state.selected.set(it.id, it);
  syncSelection();
}

// ---------------------------------------------------------------- review by tag
function answers() {
  const open = state.items.filter((it) => it.auto.includes(state.suggest));
  return [open.filter((it) => state.selected.has(it.id)), open.filter((it) => !state.selected.has(it.id))].map((l) => l.map((it) => it.id));
}
function renderDecide() {
  const [yes, no] = answers();
  $("decideTag").textContent = tr('Това ли е "{tag}"?', { tag: state.suggest });
  $("decideOk").textContent = yes.length && no.length ? tr("Потвърди {yes}, отхвърли {no}", { yes: number(yes.length), no: number(no.length) })
    : yes.length ? tr("Потвърди {n}", { n: number(yes.length) }) : no.length ? tr("Отхвърли {n}", { n: number(no.length) }) : tr("Следващ таг");
  $("decideOk").disabled = !state.done;
}
async function decide() {
  const [yes, no] = answers(), name = state.suggest;
  $("decideOk").disabled = true;
  try {
    if (yes.length || no.length) {
      const data = await api("/api/tags/decide", { tags: [name], yes, no });
      toast(`${name}: ${[yes.length && plural(yes.length, "{n} потвърдена|{n} потвърдени"), no.length && plural(no.length, "{n} отхвърлена|{n} отхвърлени")].filter(Boolean).join(", ")}`,
        { action: tr("Отмени"), run: () => undo(data.undo) });
      pollSoon(4500);
    }
    await loadTags();
    await reviewTag(waitingTags().find((t) => t.name !== name)?.name || "");  // the next one with most suggestions
    focusPhoto(0);
  } catch (e) { fail(e); renderDecide(); }
}

const DONE = { add: tr("Добавено"), remove: tr("Махнато"), confirm: tr("Потвърдено"), unconfirm: tr("Върнато за преглед") };
export async function changeTags(action, ids, tags) {
  if (!ids.length || (!tags.length && action !== "confirm")) return;
  try {
    const data = await api(`/api/tags/${action}`, { ids, tags, ...(action === "confirm" && { chance: group() }) });
    applyTags(data.tags);
    // one photo: only what disappears needs words, the rest is seen on the photo
    if (ids.length > 1 || action === "remove") {
      toast(`${DONE[action]}${tags.length ? `: ${tags.join(", ")}` : ""}${ids.length > 1 ? ` (${photos(ids.length)})` : ""}`, { action: tr("Отмени"), run: () => undo(data.undo) });
    }
    return data;
  } catch (e) { fail(e); }
}
// "photo", "document", "other", or "auto" for the program to decide again
export async function changeKind(ids, kind) {
  if (!ids.length) return;
  try {
    const data = await api("/api/kind", { ids, kind });
    applyKinds(data.kinds);
    const what = { photo: tr("Вид снимка"), document: tr("Вид документ"), other: tr("Вид друго"), auto: tr("Видът ще се познае автоматично") }[kind];
    toast(ids.length > 1 ? `${what} (${photos(ids.length)})` : what, { action: tr("Отмени"), run: () => undo(data.undo) });
  } catch (e) { fail(e); }
}
function applyKinds(kinds) {
  for (const [id, k] of Object.entries(kinds)) {
    state.touched.add(+id);
    for (const it of same(id)) Object.assign(it, k);
  }
  if (state.viewIndex >= 0) renderViewerKind();
  loadTags().catch(() => {});
  pollSoon(4500);
}
function applyTags(tags) {
  for (const [id, t] of Object.entries(tags)) {
    state.touched.add(+id);
    for (const it of same(id)) { Object.assign(it, t); refreshCard(it); }
  }
  syncSelection();
  if (state.viewIndex >= 0) renderViewerTags();
  loadTags().catch(() => {});
  pollSoon(4500);  // learned tags follow about 3 s later
}
// Takes back the last action; with a number, only if it is still the last one.
export async function undo(id) {
  try {
    const r = await api("/api/undo", id == null ? {} : { id });
    if (r.global) { await loadTags(); await refreshLoaded(); } else if (Object.keys(r.kinds).length) applyKinds(r.kinds); else if (r.turned) applyTurn(r.rotation); else applyTags(r.tags);
    window.dispatchEvent(new Event("tags-changed"));
    // of one photo: which one, and in the opened photo go to it, so that the change is seen
    const [it] = !r.global && r.ids.length === 1 ? same(r.ids[0]) : [];
    toast(`${tr("Отменено: {what}", { what: r.label })}${it ? ` (${it.name})` : ""}`);
    if (it && state.viewIndex >= 0) await showInViewer(it);
  } catch (e) { fail(e); }
}
// turning changes only how the photo is shown; the file stays as it is
export async function rotate(ids, degrees) {
  if (!ids.length) return;
  try {
    const data = await api("/api/rotate", { ids, degrees });
    applyTurn(data.rotation);
    toast(ids.length > 1 ? tr("Завъртяни са {photos}", { photos: photos(ids.length) }) : degrees > 0 ? tr("Завъртяна надясно") : tr("Завъртяна наляво"), { action: tr("Отмени"), run: () => undo(data.undo) });
  } catch (e) { fail(e); }
}
function applyTurn(rotation) {
  for (const [id, r] of Object.entries(rotation)) {
    for (const it of same(id)) { it.rotation = r; refreshCard(it); }
  }
  if (state.viewIndex >= 0) renderViewer();
  pollSoon(2500);  // recognised again
}
export async function requestOcr(ids) {
  try {
    await api("/api/ocr/run", { ids });
    toast(ids.length === 1 ? tr("Текстът се разпознава във фон") : tr("Текстът на {photos} се разпознава във фон", { photos: photos(ids.length) }), { ms: 3000 });
    pollSoon(800);
    return true;
  } catch (e) { fail(e); }
}
// Update the tags of the photos already on the page, keeping their order and the scroll position.
export async function refreshLoaded() {
  if (state.coming && state.items.length) return;  // everything is new in a moment
  if (!state.items.length) return reload();
  const id = state.reqId, n = state.items.length;
  let total = state.total, news = null;
  for (let at = 0; at < n; at += BIG_PAGE) {
    const p = query(); p.set("offset", at); p.set("limit", Math.min(BIG_PAGE, n - at)); p.set("again", "1");
    if (state.found.order) p.set("order", state.found.order);  // so that the server keeps it for the next pages
    const data = await api("/api/images?" + p);
    if (id !== state.reqId) return;
    total = data.total; news ??= data.news;
    for (const f of data.items) {
      const it = state.byId.get(f.id), changed = it && ["tags", "auto", "info", "confirmed", "kind", "kind_by", "copies", "why"].filter((k) => JSON.stringify(it[k]) !== JSON.stringify(f[k]));
      if (!it || !changed.length) continue;
      for (const k of changed) it[k] = f[k];
      refreshCard(it);
    }
  }
  state.news = news;
  if (total !== state.total && state.found.mode !== "meaning") { state.total = total; renderCount(); }
  syncSelection();
  if (state.viewIndex >= 0) { renderViewerTags(); renderViewerCopies(); }
}
// The search for duplicates found more. The list of them is loaded again, unless the user is working in it.
export async function foundDuplicates() {
  await loadTags();
  if (state.view === "duplicates" && !state.screen && state.viewIndex < 0 && !state.selected.size) return reload();
  return refreshLoaded();
}

// ---------------------------------------------------------------- tags at the side
// A tag is searched as a tag (needle) and not as a word, which would be a description.
const placeOfTag = (name) => ` ${$("q").value.toLowerCase()} `.indexOf(` ${needle(name)} `);  // -1: it is not searched
export async function loadTags() {
  const only = state.kind ? `?kind=${state.kind}` : "", asked = state.kind;
  const [tags, counts, kinds] = await Promise.all([api("/api/tags" + only), api("/api/counts" + only), api("/api/kinds")]);
  if (asked !== state.kind) return;  // another choice came meanwhile
  state.tags = tags; state.counts = counts;
  document.querySelectorAll("#kinds [data-n]").forEach((s) => { s.textContent = number(kinds[s.dataset.n]); });
  $("tagList").replaceChildren(...tags.map((t) => el("option", { value: t.name })));
  $("searchTags").replaceChildren(...tags.map((t) => el("option", { value: needle(t.name), label: t.name })));
  renderTagList(); renderViews();
}
function searchTag(name, add) {
  if (state.screen) showScreen("");
  const now = $("q").value.trim(), n = needle(name), at = placeOfTag(name);
  if (!add) { closeSide(); state.like = null; }
  if (state.view === "untagged") { state.view = ""; renderViews(); }  // a tag cannot be found among photos without tags
  const old = $("q").value;
  search(at >= 0 ? `${old.slice(0, at).trimEnd()} ${old.slice(at + n.length).trimStart()}`.trim() : add && now ? `${now} ${n}` : n);
}
let currentTag = null;  // Tab goes to one tag only; the arrows move between the tags and to their plus
function renderTagList() {
  const f = $("tagFilter").value.trim().toLowerCase();
  const list = state.tags.filter((t) => !f || t.name.includes(f));
  if (!list.some((t) => t.name === currentTag)) currentTag = list.length ? list[0].name : null;
  $("tagTotal").textContent = state.tags.length ? number(state.tags.length) : "";
  keepFocus($("tags"), () => $("tags").replaceChildren(...(list.length ? list.map((t) => {
    const on = placeOfTag(t.name) >= 0;
    return el("li", { "data-tag": t.name },
      el("button", { type: "button", className: "item", "aria-pressed": String(on), "data-key": `tag:${t.name}`, tabIndex: t.name === currentTag ? 0 : -1,
        title: `${photos(t.count)}${t.auto ? `, ${tr("{n} за преглед", { n: number(t.auto) })}` : ""}\n${tr("Ctrl+клик добавя тага към търсенето")}`,
        onclick: (ev) => searchTag(t.name, ev.shiftKey || ev.ctrlKey || ev.metaKey) },
        el("span", { className: "grow" }, t.name), el("span", { className: "n" }, number(t.count))),
      btn({ icon: on ? "x" : "plus", kind: "quiet more", small: true, "data-key": `more:${t.name}`, tabIndex: -1,
        title: on ? tr("Махни от търсенето: {tag}", { tag: t.name }) : tr("Добави към търсенето: {tag}", { tag: t.name }), onclick: () => searchTag(t.name, true) }));
  }) : [el("li", {}, el("p", { className: "muted small" }, state.tags.length ? tr("Няма такъв таг.") : tr("Още няма тагове.")))])));
}
$("tags").addEventListener("focusin", (e) => {
  const name = e.target.closest("li").dataset.tag;
  if (name === currentTag) return;
  currentTag = name;
  for (const b of $("tags").querySelectorAll(".item")) b.tabIndex = b.parentNode.dataset.tag === name ? 0 : -1;
});
$("tags").addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const li = e.target.closest("li"), [name, plus] = li.children;
  const to = { ArrowDown: li.nextElementSibling, ArrowUp: li.previousElementSibling, Home: li.parentNode.firstElementChild, End: li.parentNode.lastElementChild }[e.key];
  const next = e.key === "ArrowRight" ? plus : e.key === "ArrowLeft" ? name : to && to.children[e.target === plus ? 1 : 0];
  if (!next && !e.key.startsWith("Arrow")) return;
  e.preventDefault();
  if (next) next.focus();
});
$("tagFilter").addEventListener("keydown", (e) => { if (e.key === "ArrowDown" && currentTag) { e.preventDefault(); $("tags").querySelector("[tabindex='0']").focus(); } });

// ---------------------------------------------------------------- the folders at the side, the open ones are ticked
function statsText(s) {
  const skipped = Object.values(s.skipped).reduce((a, b) => a + b, 0);
  const said = [s.added && tr("нови {n}", { n: number(s.added) }), s.updated && tr("променени {n}", { n: number(s.updated) }),
    s.moved && tr("преместени {n}", { n: number(s.moved) }), s.missing && tr("изчезнали {n}", { n: number(s.missing) })].filter(Boolean);
  return `${said.length ? said.join(", ").replace(/^./, (c) => c.toUpperCase()) : tr("Няма промени")}${skipped ? `, ${tr("прескочени {n}", { n: number(skipped) })}` : ""}`;
}
export async function loadRoots() {
  const data = await api("/api/start");
  if (otherFolders(data.open)) return;
  state.folders = data.open;
  $("version").textContent = tr("Версия {version}", { version: data.version });
  $("backupError").hidden = !data.backup_error || seenError === data.backup_error;
  $("backupError").replaceChildren(icon("triangle-alert"), el("div", { className: "grow" }, data.backup_error),
    btn({ icon: "x", kind: "quiet", small: true, title: tr("Скрий"), onclick: () => { seenError = data.backup_error; $("backupError").hidden = true; } }));
  const skipped = Object.entries(data.skipped), n = skipped.reduce((sum, [, k]) => sum + k, 0);
  $("skipped").hidden = !n;
  $("skipped").replaceChildren(icon("image-off"), el("span", { className: "grow" }, tr("Прескочени файлове")), el("span", { className: "n" }, number(n)));
  $("skipped").onclick = () => dialog({ title: tr("Прескочени файлове"), body: [
    el("p", {}, several() ? tr("В папките има файлове, които галерията не показва. Те остават на мястото си.")
      : tr("В папката има файлове, които галерията не показва. Те остават на мястото си.")),
    el("ul", { className: "lines" }, skipped.map(([why, k]) => el("li", {}, el("span", { className: "a" }, why[0].toUpperCase() + why.slice(1)), el("span", { className: "c" }, number(k)))))] });
  keepFocus($("folder"), () => $("folder").replaceChildren(...data.folders.map((f) => folderRow(f, data.open.includes(f.path), data.folders.length > 1))));
  lastStays();
  renderAbsent(data);
}
function folderRow(f, open, choice) {
  const box = choice && el("input", { type: "checkbox", checked: open, disabled: !open && !f.exists, value: f.path, "data-key": `folder:${f.path}`, onchange: () => showFolders(box) });
  return el("li", { title: f.path, className: open ? "" : "closed" }, el(choice ? "label" : "div", { className: "row1" }, box,
    el("span", { className: "grow" }, el("span", { className: "name" }, nameOf(f.path)), el("span", { className: "where path" }, el("bdi", { dir: "ltr" }, shortPlace(f.path, 3))),
      f.waiting ? el("span", { className: "where" }, plural(f.waiting, "{n} чака обработка|{n} чакат обработка")) : null),
    f.exists ? el("span", { className: "n" }, number(f.count)) : el("span", { className: "gone" }, tr("липсва"))));
}
// the gallery always shows something, so the only ticked folder keeps its tick
function lastStays() {
  const on = [...$("folder").querySelectorAll("input:checked")];
  for (const b of $("folder").querySelectorAll("input:checked, input[data-last]")) {
    const last = b.checked && on.length === 1;
    if (last || b.dataset.last) b.disabled = last;
    if (last) b.dataset.last = "1"; else delete b.dataset.last;
    b.title = last ? tr("Поне една папка остава отворена") : "";
  }
}
let asked = 0, showing = Promise.resolve();
function showFolders(box) {
  if (textDirty()) { box.checked = !box.checked; return toast(tr("Първо запазете текста")); }
  const mine = ++asked, paths = [...$("folder").querySelectorAll("input:checked")].map((b) => b.value);
  box.closest("li").classList.toggle("closed", !box.checked);
  lastStays();
  state.folders = null;  // unknown until the server answers, so that the change is not taken for one from another window
  showing = showing.then(async () => {
    if (mine !== asked) return;  // another tick came meanwhile, and it sends all of them
    try { await api("/api/show", { paths }); } catch (e) { fail(e); }
    if (mine !== asked) return;
    state.folders = null;
    clearSelection();
    await loadRoots(); await loadTags();
    await (state.like || state.suggest ? setView(state.view) : reload({ stay: true }));
    window.dispatchEvent(new Event("tags-changed"));
    pollSoon(1000);
  }).catch(() => {});  // without a connection the red line says so, and everything is loaded when it is back
}
// The check of the files after a change of the folders found something.
export async function filesChecked(message) {
  if (message) toast(message, { ms: 7000 });
  await loadRoots(); await loadTags();
  await (state.viewIndex < 0 && !state.screen && !state.selected.size && !state.suggest ? reload({ stay: true }) : refreshLoaded());
}
const several = () => (state.folders || []).length > 1;
// the folders that were chosen too, but could not be opened
let dismissed = "", seenError = "";
function renderAbsent({ open, absent }) {
  const all = absent.map((a) => a.path), key = all.join("\n");
  $("absent").hidden = !all.length || dismissed === key;
  const again = btn({ label: tr("Провери пак"), icon: "refresh-cw", small: true, onclick: () => busy(again, tr("Провери пак"), async () => {
    if (textDirty()) return toast(tr("Първо запазете текста"));
    await api("/api/open", { paths: [...open, ...all] });
    location.replace("/start#opening");
  }) });
  $("absent").replaceChildren(icon("triangle-alert"), el("div", { className: "grow" }, absent.map((a) => el("div", {}, sentence(a.message))),
    all.length > 1 ? tr("Другите папки са отворени, а снимките и таговете от тези се пазят.") : tr("Другите папки са отворени, а снимките и таговете от тази се пазят.")), again,
    btn({ icon: "x", kind: "quiet", small: true, title: tr("Скрий"), onclick: () => { dismissed = key; $("absent").hidden = true; } }));
}
// Another window opened other folders, or the program was started again: this page is old.
export function otherFolders(now) {
  if (state.folders == null || now.join("\n") === state.folders.join("\n")) return false;
  if (!textDirty()) location.replace("/");
  return true;
}
// the start screen; "replace" keeps no history, and only a window without history may close itself
const changeFolder = () => location.replace("/start");
export async function refreshAll() { await loadRoots(); await loadTags(); await reload(); window.dispatchEvent(new Event("tags-changed")); }

// ---------------------------------------------------------------- the side on small screens
export function closeSide() {
  if (!$("sidebar")?.classList.contains("show")) return;
  $("sidebar").classList.remove("show"); $("shade").hidden = true; $("content").inert = false; $(state.screen ? "tmSide" : "sideOpen").focus();
}
$("sideOpen").onclick = $("tmSide").onclick = () => { $("sidebar").classList.add("show"); $("shade").hidden = false; $("content").inert = true; $("sideClose").focus(); };
$("sideClose").onclick = closeSide;
$("shade").onclick = closeSide;
matchMedia("(min-width: 901px)").addEventListener("change", closeSide);

// ---------------------------------------------------------------- wiring
const searchNow = () => reload({ stay: true });
$("q").addEventListener("input", () => { clearTimeout(typing); $("qClear").hidden = !$("q").value; typing = setTimeout(searchNow, 250); if ($("q").value) getReady(); });
$("q").addEventListener("keydown", (e) => { if (e.key === "Enter") searchNow(); });
$("searchMode").addEventListener("click", (e) => { const b = e.target.closest("[data-how]"); if (b && b.dataset.how !== state.how) { state.how = b.dataset.how; searchNow(); } });
$("qClear").onclick = () => { search(""); $("q").focus(); };
$("sort").onchange = () => reload();
$("tagFilter").oninput = renderTagList;
$("views").addEventListener("click", (e) => { const b = e.target.closest("[data-view]"); if (b) setView(b.dataset.view); });
$("kinds").addEventListener("click", (e) => { const b = e.target.closest("[data-kind]"); if (b) setKind(b.dataset.kind); });
$("bulkKind").onchange = (e) => { const kind = e.target.value; e.target.value = ""; if (kind) changeKind(selectedIds(), kind); };
$("changeFolder").onclick = changeFolder;
$("rescan").onclick = () => busy($("rescan"), "", async () => {
  const r = await api("/api/scan", {}); toast([statsText(r.stats), ...r.stats.away].join(". "), { ms: r.stats.away.length ? 7000 : 4000 }); await refreshAll();
});
$("bulkForm").onsubmit = (e) => {
  e.preventDefault();
  const tags = splitTags($("bulkTag").value);
  if (!tags.length) return $("bulkTag").focus();
  changeTags("add", selectedIds(), tags).then((ok) => { if (ok) $("bulkTag").value = ""; });
};
$("bulkConfirm").onclick = () => changeTags("confirm", selectedIds(), []);
$("bulkRot").onclick = () => rotate(selectedIds(), 90);
$("bulkOcr").onclick = () => requestOcr(selectedIds());
$("selAll").onclick = async () => {
  if (allSelected()) return clearSelection();
  if (allLoaded()) return selectAll();
  await busy($("selAll"), tr("Избиране..."), selectAll);
  syncSelection();  // the button has its own words again
};
$("selNone").onclick = clearSelection;
$("likeStop").onclick = endSimilar;
$("byTag").onchange = (e) => reviewTag(e.target.value);
$("decideStop").onclick = () => { $("byTag").focus(); reviewTag(""); };
$("decideOk").onclick = decide;
// while the list is loading there is nothing to open yet
$("startReview").onclick = () => { if (state.items.length) openViewer(Math.max(0, state.items.findIndex((it) => pending(it).length))); };
$("chance").addEventListener("click", (e) => { const b = e.target.closest("[data-chance]"); if (b && b.dataset.chance !== state.chance) setChance(b.dataset.chance); });
