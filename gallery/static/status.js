// The state of the automatic tagging in the background, asked from time to time.
import { $, api, number, plural, store } from "/static/ui.js";
import { foundDuplicates, loadTags, otherFolders, refreshLoaded, state } from "/static/gallery.js";
import { renderViewerText, textDirty } from "/static/viewer.js";
import { settingsStatus } from "/static/settings.js";

export let ocrInfo = { available: false };
export let autoInfo = { state: "off", message: "" };
export function setInfo(status, ocr) { autoInfo = status; ocrInfo = ocr; }

// the files are still compared, to find the ones that are there twice
export const finding = () => copies.working;
let copies = { working: false };

let timer, before = "", updated = 0, online = true;
export function pollSoon(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }

const mb = (bytes) => Math.round(Math.min(bytes, 1.5e9) / 1e6);
const LABEL = {
  loading: (s) => (s.total ? `Модел: ${mb(s.done)} от около ${mb(s.total)} MB` : "Зареждане на модела..."),
  embedding: (s) => (s.total ? `Разпознаване: ${number(s.done)} от ${number(s.total)}` : "Разпознаване..."),
  ocr: (s) => (s.total ? `Четене на текст: ${number(s.done)} от ${number(s.total)}` : "Четене на текст..."),
  tagging: () => "Поставяне на тагове...",
  error: () => "Грешка в тагването",
  off: () => "Тагването е изключено",
  disabled: () => "Разпознаването е изключено",
};
export async function poll() {
  clearTimeout(timer);
  if (!$("app")) return;  // the program was closed from here
  let next = 10000;
  try {
    const { status: st, ocr, folders, duplicates, kind_dropped: dropped } = await api("/api/auto");
    otherFolders(folders);
    setInfo(st, ocr); copies = duplicates;
    $("bulkOcr").hidden = !ocr.available;
    $("kindDropped").textContent = plural(dropped, "предложение", "предложения");
    $("kindNotice").hidden = !dropped || store.get("kindNotice") === "1";
    const tagging = ["loading", "embedding", "ocr", "tagging"].includes(st.state), bad = st.state === "error";
    const busy = tagging || copies.working, now = tagging || !copies.working ? st : copies;
    $("autoText").textContent = now === copies ? `Търсене на дубликати: ${number(copies.done)} от ${number(copies.total)}` : (LABEL[st.state] || (() => "Таговете са обновени"))(st);
    $("autoStatus").title = st.message || "Настройки на автоматичното тагване";
    const known = now.state !== "tagging" && now.total > 0;
    $("autoBar").hidden = !busy; $("autoBar").classList.toggle("wait", !known);
    $("autoBar").firstElementChild.style.width = known ? `${Math.min(100, (100 * now.done) / now.total)}%` : "";
    for (const b of [$("autoStatus"), $("sideOpen")]) { b.classList.toggle("busy", busy); b.classList.toggle("err", bad); }
    const changed = before && ["ready", "disabled"].includes(st.state) && st.updated !== updated;
    if (changed) {
      await loadTags(); await refreshLoaded();
      window.dispatchEvent(new Event("tags-changed"));
      if (state.viewIndex >= 0 && !textDirty()) renderViewerText();
    }
    if (state.news != null && copies.news !== state.news) await foundDuplicates();
    settingsStatus(changed);
    before = st.state; updated = st.updated;
    if (busy) next = 1500;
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
