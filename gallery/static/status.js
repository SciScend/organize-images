// The state of the automatic tagging in the background, asked from time to time.
import { $, api, bytesText, language, number, plural, store, tr } from "/static/ui.js";
import { filesChecked, foundDuplicates, loadTags, otherFolders, refreshLoaded, searchChanged, state } from "/static/gallery.js";
import { renderViewerText, textDirty } from "/static/viewer.js";
import { settingsStatus } from "/static/settings.js";

export let ocrInfo = { available: false };
export let autoInfo = { state: "off", message: "" };
export let searchInfo = { models: [], download: null, texts: { done: 0, total: 0 } };  // what the search by meaning has and needs
export function setInfo({ status, ocr, models, download, search }) { autoInfo = status; ocrInfo = ocr; searchInfo = { models, download, texts: search.texts }; }
export const downloadText = ({ done, total }) => tr("Изтеглят се модели: {done} от {total}.", { done: bytesText(done), total: bytesText(total) });

// the files are still compared, to find the ones that are there twice
export const finding = () => copies.working;
let copies = { working: false };

let timer, before = "", updated = 0, online = true, checked = null;
export function pollSoon(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }

const mb = (bytes) => Math.round(Math.min(bytes, 1.5e9) / 1e6);
const far = ({ done, total }) => ({ done: number(done), total: number(total) });
const LABEL = {
  loading: (s) => (s.total ? tr("Модел: {done} от около {total} MB", { done: mb(s.done), total: mb(s.total) }) : tr("Зареждане на модела...")),
  embedding: (s) => (s.total ? tr("Разпознаване: {done} от {total}", far(s)) : tr("Разпознаване...")),
  ocr: (s) => (s.total ? tr("Четене на текст: {done} от {total}", far(s)) : tr("Четене на текст...")),
  tagging: () => tr("Поставяне на тагове..."),
  indexing: (s) => (s.total ? tr("Подготовка за търсене: {done} от {total}", far(s)) : tr("Подготовка за търсене...")),
  error: () => tr("Грешка в тагването"),
  off: () => tr("Тагването е изключено"),
  disabled: () => tr("Разпознаването е изключено"),
};
export async function poll() {
  clearTimeout(timer);
  if (!$("app")) return;  // the program was closed from here
  let next = 10000;
  try {
    const was = state.folders, now = await api("/api/auto"), { status: st, ocr, folders, duplicates, kind_dropped: dropped, download, search } = now;
    if (was === state.folders) otherFolders(folders);  // not when they were changed from here meanwhile
    // changed in another window; not under the hands of somebody who works here
    if (now.settings.language !== language && !textDirty() && !state.screen && !state.selected.size && !document.querySelector("dialog[open]")) return location.reload();
    setInfo(now); copies = duplicates;
    $("bulkOcr").hidden = !ocr.available;
    $("kindDropped").textContent = plural(dropped, "{n} предложение|{n} предложения");
    $("kindNotice").hidden = !dropped || store.get("kindNotice") === "1";
    const tagging = ["loading", "embedding", "ocr", "tagging", "indexing"].includes(st.state), bad = st.state === "error";
    const busy = tagging || copies.working, work = tagging || !copies.working ? st : copies;
    $("autoText").textContent = work === copies ? tr("Търсене на дубликати: {done} от {total}", far(copies)) : (LABEL[st.state] || (() => tr("Таговете са обновени")))(st);
    $("autoStatus").title = st.message || tr("Настройки на автоматичното тагване");
    const known = work.state !== "tagging" && work.total > 0;
    $("autoBar").hidden = !busy; $("autoBar").classList.toggle("wait", !known);
    $("autoBar").firstElementChild.style.width = known ? `${Math.min(100, (100 * work.done) / work.total)}%` : "";
    for (const b of [$("autoStatus"), $("sideOpen")]) { b.classList.toggle("busy", busy); b.classList.toggle("err", bad); }
    const changed = before && ["ready", "disabled"].includes(st.state) && st.updated !== updated;
    if (changed) {
      await loadTags(); await refreshLoaded();
      window.dispatchEvent(new Event("tags-changed"));
      if (state.viewIndex >= 0 && !textDirty()) renderViewerText();
    }
    if (state.news != null && copies.news !== state.news) await foundDuplicates();
    if (checked != null && checked !== now.checked.n) { checked = now.checked.n; await filesChecked(now.checked.message); }
    checked = now.checked.n;
    searchChanged(search.texts);
    settingsStatus(changed);
    before = st.state; updated = st.updated;
    if (busy || download) next = 1500;
  } catch (e) { if (!online) next = 3000; }
  pollSoon(next);
}
// Every request reports whether the server answered. When it comes back, the page loads its data again.
export function onConnection(retry) {
  window.addEventListener("connection", (e) => {
    if (e.detail === online) return;
    online = e.detail; $("offline").hidden = online;
    if (online) retry(); else pollSoon(3000);
  });
}
