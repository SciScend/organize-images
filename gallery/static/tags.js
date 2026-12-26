// Putting the tags in order: a new name, merging two tags, deleting one. All of it can be taken back.
import { $, api, btn, confirmAsk, dialog, el, fail, number, photos, toast } from "/static/ui.js";
import { closeSide, loadTags, refreshLoaded, undo } from "/static/gallery.js";
import { pollSoon } from "/static/status.js";

let tags = [], editing = null, box = null;
const list = el("ul", { className: "lines order" });
const find = el("input", { className: "field", type: "search", placeholder: "Намери таг", "aria-label": "Намери таг", autocomplete: "off", oninput: () => render() });

export async function openTags() {
  try { tags = await api("/api/tags/all"); } catch (e) { return fail(e); }
  closeSide(); find.value = ""; editing = null; render();
  box = dialog({ title: "Подреждане на таговете", className: "settings", width: "680px", body: [
    el("p", { className: "muted small" }, "Промяната важи за снимките във всички папки, а също за речника, правилата, имената на папки и таговете, избрани от Opus. Две имена се сливат, когато преименувате едното на другото."),
    el("div", { className: "addline" }, find), list], onclose: () => { box = null; } });
  find.focus();
}
function render(focus) {
  const f = find.value.trim().toLowerCase(), shown = tags.filter((t) => t.name.includes(f));
  list.replaceChildren(...shown.map((t) => (t.name === editing ? editRow(t) : row(t))));
  if (!shown.length) list.append(el("li", {}, el("p", { className: "muted small" }, tags.length ? "Няма такъв таг." : "Още няма тагове.")));
  const at = focus && [...list.querySelectorAll("[data-of]")].find((b) => b.dataset.of === focus);
  if (at) at.focus();
}
function row(t) {
  return el("li", {}, el("strong", { className: "a" }, t.name),
    el("span", { className: "c small" }, photos(t.count), t.auto ? el("span", { className: "muted" }, `, ${number(t.auto)} за преглед`) : null),
    btn({ icon: "pencil", kind: "quiet", small: true, title: `Преименувай: ${t.name}`, "data-of": t.name, onclick: () => { editing = t.name; render(); list.querySelector("input").select(); } }),
    btn({ icon: "trash-2", kind: "quiet", small: true, title: `Изтрий от всички снимки: ${t.name}`, onclick: () => remove(t) }));
}
function editRow(t) {
  const name = el("input", { className: "field a", type: "text", value: t.name, "aria-label": `Ново име на ${t.name}`, autocomplete: "off" });
  const stop = () => { editing = null; render(t.name); };
  name.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); stop(); } });
  const form = el("form", { className: "row grow", onsubmit: (e) => { e.preventDefault(); rename(t, name.value); } }, name,
    btn({ label: "Запази", small: true, type: "submit", kind: "primary" }), btn({ label: "Отказ", small: true, kind: "quiet", onclick: stop }));
  return el("li", {}, form);
}
async function rename(t, typed) {
  const to = typed.replace(/"/g, " ").trim().replace(/\s+/g, " ").toLowerCase();
  if (!to || to === t.name) { editing = null; return render(t.name); }
  const other = tags.find((x) => x.name === to);
  if (other && !(await confirmAsk(`Да се слее ли "${t.name}" с "${to}"?`, `Снимките с двата тага ще останат само с "${to}": ${photos(t.count)} и ${photos(other.count)}.`, "Слей", "primary"))) return;
  await change("rename", { old: t.name, new: to }, other ? `"${t.name}" е слят с "${to}"` : `"${t.name}" вече е "${to}"`, to);
}
const remove = (t) => change("delete", { tag: t.name }, `"${t.name}" е изтрит от ${photos(t.count)} и няма да се предлага`);
async function change(what, body, text, focus) {
  let r;
  try { r = await api(`/api/tags/${what}`, body); } catch (e) { return fail(e); }
  editing = null;
  toast(text, { action: "Отмени", run: () => undo(r.undo) });
  await refresh(focus);
  if (!focus) find.focus();
  refreshLoaded().catch(() => {}); pollSoon(4500);
}
async function refresh(focus) {
  try { tags = await api("/api/tags/all"); await loadTags(); } catch (e) { return fail(e); }
  render(focus);
}
window.addEventListener("tags-changed", () => { if (box) refresh(); });
$("openTags").onclick = openTags;
