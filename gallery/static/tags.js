// "Управление на таговете": what photos stand behind every tag, a new name, merging, deleting,
// and all photos of one tag with the wrong ones taken out at once. All of it can be taken back.
import { $, allButton, api, btn, confirmAsk, dialog, el, emptyState, fail, icon, keepFocus, number, percent, photos, plural, sourceText, store, toast, tr } from "/static/ui.js";
import { closeSide, imageUrl, loadTags, refreshLoaded, showScreen, sizeOf, state, thumbUrl, undo } from "/static/gallery.js";
import { pollSoon } from "/static/status.js";

let tags = [];       // all of them, from the server
let shown = [];      // the ones that the search and the filters leave
let editing = null;  // the tag whose name is being changed
let one = null;      // the opened tag: { name, items, last }
let last = null;     // the last picked tag, for Shift
const picked = new Set(), wrong = new Set(), filters = new Set();
const FILTERS = { new: [tr("Нови от Opus"), (t) => t.new], auto: [tr("С непотвърдени"), (t) => t.auto], single: [tr("Само на 1 снимка"), (t) => t.count === 1] };
// a tag is one for all folders, so an action on it also reaches photos that are not in the gallery now
const outside = (n) => tr("{n} извън отворените папки", { n: number(n) });
const awayText = (n) => (n ? ` ${plural(n, "{n} от тях е извън отворените папки.|{n} от тях са извън отворените папки.")}` : "");
const manyTags = (n) => plural(n, "{n} таг|{n} тага");
const byName = (a, b) => a.name.localeCompare(b.name, "bg");

// ---------------------------------------------------------------- a grid of cards
// Cards are made a screen or two at a time. Tab goes to one card, the arrows move between them.
const STEP = 60;
function cardGrid(box, end, { idOf, make, keys, drawn }) {
  const made = new Map();  // id -> { was, card }: a card that did not change stays, with its pictures
  let list = [], limit = STEP, current = null;
  const id = (card) => card && card.dataset.id;
  const cards = () => [...box.children];
  const setTab = (card, on) => card.querySelectorAll("button").forEach((b) => { b.tabIndex = on ? 0 : -1; });
  function makeCurrent(card) {
    const old = cards().find((c) => id(c) === current);
    if (old && old !== card) setTab(old, false);
    current = id(card); setTab(card, true);
  }
  function build(x) {
    const k = String(idOf(x)), was = JSON.stringify(x), old = made.get(k);
    if (old && old.was === was) return old.card;
    const card = make(x);
    card.dataset.id = k; setTab(card, k === current); made.set(k, { was, card });
    return card;
  }
  function paint() {
    if (!list.slice(0, limit).some((x) => String(idOf(x)) === current)) current = list.length ? String(idOf(list[0])) : null;
    keepFocus(box, () => box.replaceChildren(...list.slice(0, limit).map(build)));
    cards().forEach((c) => setTab(c, id(c) === current));
    drawn();
    watch.unobserve(end); watch.observe(end);  // it tells again whether the end is near
  }
  const watch = new IntersectionObserver((es) => {
    if (!es[0].isIntersecting || limit >= list.length) return;
    box.append(...list.slice(limit, limit += STEP).map(build));
    drawn();
    watch.unobserve(end); watch.observe(end);
  }, { root: end.parentNode, rootMargin: "900px" });
  function focus(k, what = ".open") {
    const i = Math.max(0, list.findIndex((x) => String(idOf(x)) === String(k)));
    if (!list.length) return false;
    if (i >= limit) { limit = i + STEP; paint(); }
    const card = box.children[i];
    makeCurrent(card); card.scrollIntoView({ block: "nearest" });
    (card.querySelector(what) || card.querySelector("button")).focus({ preventScroll: true });
    return true;
  }
  box.addEventListener("focusin", (e) => { const c = e.target.closest("[data-id]"); if (c && id(c) !== current) makeCurrent(c); });
  box.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.ctrlKey || e.metaKey || e.altKey) return;
    const at = list.findIndex((x) => String(idOf(x)) === id(e.target.closest("[data-id]")));
    if (at < 0) return;
    const columns = getComputedStyle(box).gridTemplateColumns.split(" ").length;
    const to = { ArrowRight: at + 1, ArrowLeft: at - 1, ArrowDown: at + columns, ArrowUp: at - columns, Home: 0, End: list.length - 1 }[e.key];
    if (to != null) { e.preventDefault(); if (list[to]) focus(idOf(list[to])); }
    else if (keys(e, list[at])) e.preventDefault();
  });
  return {
    focus, cards, mark: drawn,
    show(items, fresh) { list = items; if (fresh) { limit = STEP; end.parentNode.scrollTop = 0; } paint(); },
    redraw(k) { made.delete(String(k)); paint(); },
  };
}
// Marks an item, or with `range` every one from the last marked to this one.
function toggle(set, list, i, from, range) {
  if (range && from != null && from >= 0) for (const x of list.slice(Math.min(from, i), Math.max(from, i) + 1)) set.add(x);
  else if (!set.delete(list[i])) set.add(list[i]);
}
function markCards(grid, set, idOf) {
  for (const c of grid.cards()) {
    const on = set.has(idOf(c.dataset.id));
    c.classList.toggle("sel", on);
    if (c.querySelector(".mark")) c.querySelector(".mark").setAttribute("aria-checked", on);  // none while the name is written
  }
}
function picture(it) {
  const img = el("img", { loading: "lazy", decoding: "async", alt: "", draggable: false });
  img.onerror = () => img.replaceWith(el("span", { className: "broken" }, icon("image-off")));
  img.src = thumbUrl(it);
  return img;
}

// ---------------------------------------------------------------- all tags
const grid = cardGrid($("tmCards"), $("tmCardsEnd"), { idOf: (t) => t.name, make: tagCard, drawn: () => markCards(grid, picked, String), keys(e, t) {
  if (e.key === " " && e.target.classList.contains("open")) pick(t, e.shiftKey);
  else if (e.key === "F2") edit(t.name);
  else if (e.key === "Delete") remove(picked.has(t.name) ? [...picked] : [t.name]);
  else return false;
  return true;
} });

function tagCard(t) {
  const open = el("button", { type: "button", className: `open n${t.thumbs.length}`, "data-key": `open:${t.name}`, title: tr("Покажи всичките му снимки (Enter)"),
    "aria-label": [t.name, photos(t.count), t.auto && tr("{n} за преглед", { n: number(t.auto) }), t.new && tr("нов от Opus")].filter(Boolean).join(", "),
    onclick: (e) => (e.shiftKey || e.ctrlKey || e.metaKey ? pick(t, e.shiftKey) : openTag(t.name)) },
  t.thumbs.length ? t.thumbs.map(picture) : el("span", { className: "broken" }, icon("image-off")));
  const check = el("button", { type: "button", className: "mark", role: "checkbox", "aria-checked": String(picked.has(t.name)), "data-key": `check:${t.name}`,
    title: tr("Избери (Интервал). С Shift избира поредица."), "aria-label": tr("Избери {name}", { name: t.name }), onclick: (e) => pick(t, e.shiftKey) }, icon("check", "s"));
  const foot = editing === t.name ? editForm(t) : el("div", { className: "foot" }, check,
    el("div", { className: "what", onclick: () => openTag(t.name) }, el("strong", {}, t.name),
      el("span", { className: "muted", title: t.gone ? tr("Липсващите са в премахната папка, изтрити са или дискът им не е свързан") : null },
        photos(t.count), t.away ? `, ${outside(t.away)}` : "", t.gone ? `, ${plural(t.gone, "{n} липсва|{n} липсват")}` : "", t.auto ? ", " : ""),
      t.auto ? el("span", { className: "badge" }, tr("{n} за преглед", { n: number(t.auto) })) : null,
      t.new ? el("span", { className: "badge new" }, icon("sparkles", "s"), tr("Нов от Opus")) : null),
    btn({ icon: "pencil", kind: "quiet", small: true, title: tr("Преименувай (F2): {tag}", { tag: t.name }), "data-key": `edit:${t.name}`, onclick: () => edit(t.name) }),
    btn({ icon: "trash-2", kind: "quiet", small: true, title: tr("Изтрий от всички снимки (Delete): {tag}", { tag: t.name }), "data-key": `delete:${t.name}`, onclick: () => remove([t.name]) }));
  return el("div", { className: "tagcard" + (picked.has(t.name) ? " sel" : ""), role: "listitem" }, open, foot);
}
function render(fresh) {
  const f = $("tmFind").value.trim().toLowerCase(), found = tags.filter((t) => t.name.includes(f));
  shown = found.filter((t) => [...filters].every((k) => FILTERS[k][1](t))).sort($("tmSort").value === "name" ? byName : (a, b) => b.count - a.count || byName(a, b));
  $("tmFilters").querySelectorAll("button").forEach((b) => {
    b.setAttribute("aria-pressed", filters.has(b.dataset.filter));
    b.querySelector(".n").textContent = number(found.filter(FILTERS[b.dataset.filter][1]).length);
  });
  $("tmCount").textContent = shown.length === tags.length ? manyTags(tags.length) : tr("{n} от {tags}", { n: number(shown.length), tags: manyTags(tags.length) });
  $("tmAll").disabled = !shown.length;
  grid.show(shown, fresh);
  $("tmEmpty").hidden = !!shown.length;
  if (!shown.length) $("tmEmpty").replaceChildren(...emptyState(tags.length
    ? { icon: "search", title: tr("Няма такива тагове"), actions: [btn({ label: tr("Покажи всички тагове"), icon: "tags", onclick: () => { filters.clear(); $("tmFind").value = ""; render(true); grid.focus(); } })] }
    : { icon: "tag", title: tr("Още няма тагове"), text: tr("Таговете идват от вас и от автоматичното тагване.") }));
  syncPicked();
}
function pick(t, range) {
  const names = shown.map((x) => x.name), i = names.indexOf(t.name);
  toggle(picked, names, i, names.indexOf(last), range); last = t.name;
  syncPicked();
}
const allPicked = () => shown.length > 0 && shown.every((t) => picked.has(t.name));
let asked = 0;
async function syncPicked() {
  grid.mark();
  allButton($("tmAll"), allPicked());
  const names = [...picked], mine = ++asked, hidden = names.filter((n) => !shown.some((t) => t.name === n));
  if (!names.length && $("tmBar").contains(document.activeElement)) grid.focus(last);
  $("tmBar").hidden = !names.length;
  if (!names.length) return;
  $("tmPicked").textContent = plural(names.length, "{n} избран таг|{n} избрани тага");
  $("tmMerge").disabled = names.length < 2;
  $("tmHidden").hidden = !hidden.length;
  $("tmHidden").replaceChildren(tr("{n} извън този списък", { n: number(hidden.length) }), icon("x", "s"));
  $("tmHidden").title = tr("Избрани са при друго търсене и действията важат и за тях. Клик ги маха от избора.");
  $("tmHidden").onclick = () => { hidden.forEach((n) => picked.delete(n)); syncPicked(); };
  try {
    const n = await api("/api/tags/affected", { tags: names });
    if (mine === asked) $("tmTouched").textContent = tr("на {photos}", { photos: photos(n.photos) });
  } catch (e) { if (mine === asked) $("tmTouched").textContent = ""; }
}

// ---------------------------------------------------------------- a new name, merging, deleting
function edit(name) {
  const old = editing; editing = name;
  if (old) grid.redraw(old);
  grid.redraw(name);
  const field = $("tmCards").querySelector("form input");
  field.focus(); field.select();
}
function stopEdit(focus) {
  const name = editing; editing = null;
  if (name == null) return;
  grid.redraw(name);
  if (focus) grid.focus(name);
  if (stale) refresh();
}
function editForm(t) {
  const name = el("input", { className: "field", type: "text", value: t.name, "aria-label": tr("Ново име на {tag}", { tag: t.name }), autocomplete: "off" });
  return el("form", { onsubmit: (e) => { e.preventDefault(); rename(t, name.value); },
    onkeydown: (e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); stopEdit(true); } } }, name,
  btn({ icon: "check", kind: "primary", type: "submit", title: tr("Запази името (Enter)") }), btn({ icon: "x", kind: "quiet", title: tr("Отказ (Esc)"), onclick: () => stopEdit(true) }));
}
// the same as normalize_tag in db.py
function clean(typed) {
  const name = typed.replace(/"/g, " ").toLowerCase().trim().replace(/\s+/g, " ").replace(/^#+/, "").replace(/^[ ,;]+|[ ,;]+$/g, "");
  const quoted = name.match(/^[\u201e\u201c\u00ab]([^\u201e\u201c\u201d\u00ab\u00bb]*)[\u201c\u201d\u00bb]$/);
  return quoted ? quoted[1].replace(/^[ ,;]+|[ ,;]+$/g, "") : name;
}
async function rename(t, typed) {
  const to = clean(typed), other = tags.find((x) => x.name === to);
  if (!to || to === t.name) return stopEdit(true);
  if (other && !(await confirmAsk(tr('Да се слее ли "{tag}" с "{to}"?', { tag: t.name, to }),
    tr('Вече има таг "{to}" на {there}. Той ще замени "{tag}" на {here}.', { to, there: photos(other.count), tag: t.name, here: photos(t.count) }) + awayText(t.away), tr("Слей"), "primary"))) return;
  await change("rename", { old: t.name, new: to }, other ? tr('"{tag}" е слят с "{to}"', { tag: t.name, to }) : tr('"{tag}" вече е "{to}"', { tag: t.name, to }), to);
}
async function remove(names) {
  let n;
  try { n = await api("/api/tags/affected", { tags: names }); } catch (e) { return fail(e); }
  const single = names.length === 1, list = names.slice(0, 12).map((x) => `"${x}"`).join(", ") + (names.length > 12 ? ` ${tr("и още {n}", { n: names.length - 12 })}` : "");
  const mine = n.manual ? ` ${single ? tr("На {n} от тях тагът е сложен или потвърден от вас.", { n: number(n.manual) }) : tr("На {n} от тях има таг, сложен или потвърден от вас.", { n: number(n.manual) })}` : "";
  if (!(await confirmAsk(single ? tr("Да се изтрие ли {tag}?", { tag: list }) : tr("Да се изтрият ли {tags}?", { tags: manyTags(names.length) }),
    `${single ? "" : `${list}\n\n`}${tr("Засяга {photos}.", { photos: photos(n.photos) })}${awayText(n.away)}${mine} ${single ? tr("Самите снимки остават, а тагът няма да се предлага пак.") : tr("Самите снимки остават, а таговете няма да се предлагат пак.")}`, tr("Изтрий")))) return;
  const next = shown.find((t, i) => !names.includes(t.name) && i > shown.findIndex((x) => x.name === names[0])) || shown.find((t) => !names.includes(t.name));
  await change("delete", { tags: names }, single ? tr("{tag} е изтрит от {photos}", { tag: list, photos: photos(n.photos) }) : tr("{tags} са изтрити от {photos}", { tags: manyTags(names.length), photos: photos(n.photos) }), next && next.name);
}
function merge(names) {
  const mine = names.map((n) => tags.find((t) => t.name === n)).filter(Boolean).sort((a, b) => b.count - a.count || byName(a, b));
  const other = el("input", { className: "field", type: "text", placeholder: tr("Друго име"), "aria-label": tr("Друго име"), autocomplete: "off", list: "tagList" });
  const line = el("p", { className: "touched", role: "status" }), radios = [];
  const choice = (value, name, beside) => {
    const r = el("input", { type: "radio", name: "into", value, onchange: () => count() });
    radios.push(r);
    return el("li", {}, el("label", { className: name ? "name" : "" }, r, name), beside);
  };
  const into = () => { const r = radios.find((x) => x.checked); return r === radios[radios.length - 1] ? clean(other.value) : r.value; };
  let turn = 0;
  async function count() {
    const to = into(), now = ++turn, old = names.filter((n) => n !== to);
    ok.disabled = !to;
    if (!to) { line.textContent = tr("Напишете името."); return; }
    try {
      const n = await api("/api/tags/affected", { tags: old });
      const there = !names.includes(to) && tags.find((t) => t.name === to);
      if (now === turn) line.textContent = (old.length === 1 ? tr('Засяга {photos}: другият таг на тях става "{to}".', { photos: photos(n.photos), to })
        : tr('Засяга {photos}: другите {tags} на тях стават "{to}".', { photos: photos(n.photos), tags: manyTags(old.length), to })) + awayText(n.away)
        + (there ? ` ${tr("Вече има такъв таг, на {photos}.", { photos: photos(there.count) })}` : "");
    } catch (e) { if (now === turn) line.textContent = e.message; }
  }
  const go = () => { const to = into(); if (!to) return other.focus(); d.close(); change("merge", { tags: names, into: to }, tr('{tags} са слети в "{to}"', { tags: manyTags(names.length), to }), to); };
  const ok = btn({ label: tr("Слей"), kind: "primary", onclick: go });
  const rows = mine.map((t) => choice(t.name, t.name, el("span", { className: "muted small" }, photos(t.count))));
  rows.push(choice("", null, other));
  radios[radios.length - 1].setAttribute("aria-label", tr("Друго име"));
  // not on focus: Tab passes through the field on its way to the buttons
  other.onclick = other.oninput = () => { radios[radios.length - 1].checked = true; count(); };
  other.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
  const d = dialog({ title: tr("Сливане на {tags}", { tags: manyTags(names.length) }), body: [el("p", {}, tr("Кое име да остане?")), el("ul", { className: "merge" }, rows), line],
    footer: [btn({ label: tr("Отказ"), kind: "quiet", onclick: () => d.close() }), ok] });
  radios[0].checked = true; radios[0].focus(); count();
}
async function change(what, body, text, focus) {
  let r;
  try { r = await api(`/api/tags/${what}`, body); } catch (e) { return fail(e); }
  if (editing) { const name = editing; editing = null; grid.redraw(name); }  // or the form would come back with an undo
  picked.clear(); last = focus;
  toast(text, { action: tr("Отмени"), run: () => undo(r.undo) });
  await refresh();
  if (state.screen === "tags" && !one && !(focus && shown.some((t) => t.name === focus) && grid.focus(focus))) $("tmFind").focus();
  others();
}
// the photos behind this screen and the list at the side; learned tags follow about 3 s later
function others() { loadTags().catch(() => {}); refreshLoaded().catch(() => {}); pollSoon(4500); }

// ---------------------------------------------------------------- the photos of one tag
const wall = cardGrid($("tmGrid"), $("tmGridEnd"), { idOf: (p) => p.id, make: photoCard, drawn: () => markCards(wall, wrong, Number), keys(e, p) {
  if (e.key !== " " || !e.target.classList.contains("open")) return false;
  mark(p, e.shiftKey);
  return true;
} });

const why = (p) => {
  const pct = percent(p.info), from = `${pct != null ? `${pct}% ` : ""}${sourceText(p.info)}`;
  return p.auto ? [el("span", { className: "badge" }, tr("Предложен")), ` ${from}`]
    : p.confirmed ? [tr("Потвърден от вас. Предложен"), ` ${from}`] : [tr("Сложен от вас")];
};
function photoCard(p) {
  const [w, h] = sizeOf(p);
  const open = el("button", { type: "button", className: "open", "data-key": `open:${p.id}`, title: p.path, "aria-label": tr("{name}. Отбележи, ако тагът не е верен", { name: p.name }), onclick: (e) => mark(p, e.shiftKey) }, picture(p));
  const check = el("button", { type: "button", className: "mark", role: "checkbox", "aria-checked": String(wrong.has(p.id)), "data-key": `check:${p.id}`,
    title: tr("Тагът не е верен (Интервал). С Shift отбелязва поредица."), "aria-label": tr("Тагът не е верен: {name}", { name: p.name }), onclick: (e) => mark(p, e.shiftKey) }, icon("x", "s"));
  const fit = el("div", { className: "fit " + (w / h >= 5 / 6 ? "wide" : "tall") }, open);
  fit.style.aspectRatio = `${w} / ${h}`;
  const line = el("div", { className: "under" }, check, el("div", { className: "fname grow", title: p.path }, p.name),
    btn({ icon: "zoom-in", kind: "quiet", small: true, title: tr("Покажи голяма: {name}", { name: p.name }), "data-key": `zoom:${p.id}`, onclick: () => big(p) }));
  return el("div", { className: "card" + (wrong.has(p.id) ? " sel" : ""), role: "listitem" }, el("div", { className: "ph" }, fit),
    line, el("div", { className: "why" }, why(p)));
}
function big(p) {
  const img = el("img", { alt: p.name, src: imageUrl(p) });
  img.onerror = () => { img.onerror = null; img.src = thumbUrl(p); };
  dialog({ title: p.name, width: "1200px", className: "big", body: [img, el("p", { className: "small muted" }, why(p))] });
}
async function openTag(name) {
  let items;
  try { items = await api("/api/tags/photos?" + new URLSearchParams({ tag: name })); } catch (e) { return fail(e); }
  if (editing) stopEdit();
  one = { name, items, last: null }; wrong.clear();
  $("tmList").hidden = true; $("tmOne").hidden = false;
  renderOne(true);
  if (!wall.focus()) $("tmBack").focus();
}
function renderOne(fresh) {
  const t = tags.find((x) => x.name === one.name);
  $("tmName").textContent = one.name;
  $("tmPhotos").textContent = photos(one.items.length) + (t && t.away ? `, ${outside(t.away)}` : "") + (t && t.gone ? `, ${plural(t.gone, "още {n} липсва|още {n} липсват")}` : "");
  wall.show(one.items, fresh);
  $("tmGone").hidden = !!one.items.length;
  $("tmAnswer").hidden = $("tmMarkAll").hidden = !one.items.length;
  if (!one.items.length) $("tmGone").replaceChildren(...emptyState({ icon: "tag", title: tr("Няма снимки с този таг"), actions: [btn({ label: tr("Към всички тагове"), icon: "tags", onclick: closeTag })] }));
  syncWrong();
}
const rest = () => one.items.filter((p) => p.auto && !wrong.has(p.id));
function syncWrong() {
  wall.mark();
  const n = wrong.size, left = rest().length;
  $("tmHint").textContent = n ? plural(n, "{n} отбелязана снимка|{n} отбелязани снимки") : tr("Отбележете снимките, на които тагът не е верен.");
  $("tmRemove").textContent = n ? tr("Махни от {photos}", { photos: number(n) }) : tr("Махни"); $("tmRemove").disabled = !n;
  $("tmConfirm").replaceChildren(el("span", {}, tr("Потвърди"), el("span", { className: "longer" }, ` ${tr("останалите")}`), left ? ` ${number(left)}` : "")); $("tmConfirm").disabled = !left;
  allButton($("tmMarkAll"), n > 0 && n === one.items.length, tr("Откажи избора"), tr("Отбележи всички"));
}
function mark(p, range) {
  const ids = one.items.map((x) => x.id), i = ids.indexOf(p.id);
  toggle(wrong, ids, i, one.last == null ? null : ids.indexOf(one.last), range); one.last = p.id;
  syncWrong();
}
// Only the photos that were on the screen are changed, not ones that got the tag meanwhile.
async function answer(button, action, ids, text) {
  if (!ids.length) return;
  button.disabled = true;  // not twice
  let r;
  try { r = await api(`/api/tags/${action}`, { ids, tags: [one.name] }); } catch (e) { fail(e); return syncWrong(); }
  if (action === "remove") wrong.clear();
  toast(text, { action: tr("Отмени"), run: () => undo(r.undo) });
  await refresh();
  if (one && !wall.focus()) $("tmGone").querySelector("button").focus();
  others();
}
function closeTag() {
  const name = one.name;
  one = null; wrong.clear();
  $("tmOne").hidden = true; $("tmList").hidden = false;
  render();
  if (!grid.focus(name)) $("tmFind").focus();
}

// ---------------------------------------------------------------- the screen
let stale = false, turn = 0;
// Loads the data again and keeps what is picked, the scroll position and the focus.
async function refresh(fresh) {
  if (state.screen !== "tags") return;
  if (editing) { stale = true; return; }  // not under the hands of someone who writes
  const mine = ++turn, name = one && one.name;
  stale = false;
  let all, items;
  try { [all, items] = await Promise.all([api("/api/tags/all"), name && api("/api/tags/photos?" + new URLSearchParams({ tag: name }))]); }
  catch (e) { return fail(e); }
  if (mine !== turn) return;  // asked again meanwhile
  if (editing) { stale = true; return; }
  tags = all;
  for (const n of [...picked]) if (!tags.some((t) => t.name === n)) picked.delete(n);
  if (one && one.name === name) {
    one.items = items;
    for (const id of [...wrong]) if (!items.some((p) => p.id === id)) wrong.delete(id);
    renderOne();
  } else if (!one) render(fresh);
}
async function openTags() {
  if (state.screen === "tags" && one) { closeSide(); return closeTag(); }
  one = null; editing = null; picked.clear(); filters.clear(); $("tmFind").value = "";
  $("tmOne").hidden = true; $("tmList").hidden = false;
  showScreen("tags"); closeSide();
  if (matchMedia("(pointer: fine)").matches) $("tmFind").focus();
  await refresh(true);
}
// where the user is here and the name that is being written, for a page that is loaded again; null when this screen is not open
export const tagsPlace = () => (state.screen !== "tags" ? null
  : { find: $("tmFind").value, one: one && one.name, editing, typed: editing && $("tmCards").querySelector("form input").value });
export async function tagsReturn(place) {
  await openTags();
  $("tmFind").value = place.find; render(true);
  if (place.one && tags.some((t) => t.name === place.one)) await openTag(place.one);
  if (!place.editing || !shown.some((t) => t.name === place.editing)) return;
  edit(place.editing); $("tmCards").querySelector("form input").value = place.typed;
}
// Esc: one step back
export function tagsBack() {
  if (one) { if (!wrong.size) return closeTag(); wrong.clear(); return syncWrong(); }
  if (picked.size) { picked.clear(); return syncPicked(); }
  leave();
}
export function tagsFind() { if (one) closeTag(); $("tmFind").focus(); $("tmFind").select(); }
function leave() { showScreen(""); document.querySelector("#views [aria-current=true]").focus(); }

$("tmFilters").append(...Object.entries(FILTERS).map(([k, [label]]) => el("button", { type: "button", className: "btn", "data-filter": k, "aria-pressed": "false",
  onclick: () => { if (!filters.delete(k)) filters.add(k); if (editing) stopEdit(); render(true); } }, label, el("span", { className: "n" }))));
$("tmSort").value = store.get("tagSort") || "count";
$("tmSort").onchange = () => { store.set("tagSort", $("tmSort").value); render(true); };
$("tmFind").oninput = () => { if (editing) stopEdit(); render(true); };
$("tmFind").addEventListener("keydown", (e) => { if (e.key === "ArrowDown") { e.preventDefault(); grid.focus(); } });
$("tmAll").onclick = () => { if (allPicked()) picked.clear(); else shown.forEach((t) => picked.add(t.name)); syncPicked(); };
$("tmNone").onclick = () => { picked.clear(); syncPicked(); };
$("tmDelete").onclick = () => remove([...picked]);
$("tmMerge").onclick = () => merge([...picked]);
$("tmClose").onclick = leave;
$("tmBack").onclick = closeTag;
$("tmMarkAll").onclick = () => { if (wrong.size === one.items.length) wrong.clear(); else one.items.forEach((p) => wrong.add(p.id)); syncWrong(); };
$("tmRemove").onclick = () => answer($("tmRemove"), "remove", [...wrong], tr('"{tag}" е махнат от {photos}', { tag: one.name, photos: photos(wrong.size) }));
$("tmConfirm").onclick = () => { const ids = rest().map((p) => p.id); answer($("tmConfirm"), "confirm", ids, tr('"{tag}" е потвърден на {photos}', { tag: one.name, photos: photos(ids.length) })); };
$("openTags").onclick = openTags;
window.addEventListener("tags-changed", () => refresh());
