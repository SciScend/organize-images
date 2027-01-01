// Start of the gallery page: loads the data and handles the keys that work everywhere.
import { $, store } from "/static/ui.js";
import { clearSelection, closeSide, loadRoots, loadTags, refreshAll, reload, restoreList, state, undo } from "/static/gallery.js";
import { loadAgain, viewerKey } from "/static/viewer.js";
import { onConnection, poll } from "/static/status.js";
import { quit } from "/static/program.js";
import { afterLanguage, openSettings } from "/static/settings.js";
import { tagsBack, tagsFind } from "/static/tags.js";

function openHelp() { closeSide(); $("help").showModal(); }
$("openHelp").onclick = openHelp;
$("quit").onclick = quit;
const seenKinds = () => { store.set("kindNotice", "1"); $("kindNotice").hidden = true; };
$("kindOk").onclick = seenKinds;
$("kindSettings").onclick = () => { seenKinds(); openSettings("general"); };
$("qHelp").onclick = openHelp;
$("helpClose").onclick = () => $("help").close();

document.addEventListener("keydown", (e) => {
  if (!$("app")) return;  // the program was closed from here
  const field = ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName) && e.target.type !== "checkbox";
  if (!field && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.code === "KeyZ") { e.preventDefault(); return undo(); }
  if (document.querySelector("dialog[open]")) return;  // the dialog has its own keys
  if (!field && !e.ctrlKey && !e.metaKey && !e.altKey) {
    if (e.key === "?" || (e.code === "Slash" && e.shiftKey)) { e.preventDefault(); return openHelp(); }
    if (state.viewIndex < 0 && (e.key === "/" || e.code === "Slash")) { e.preventDefault(); closeSide(); return state.screen ? tagsFind() : ($("q").focus(), $("q").select()); }
  }
  if (state.viewIndex >= 0) return viewerKey(e);
  if (e.key !== "Escape") return;
  if ($("sidebar").classList.contains("show")) closeSide();
  else if (e.target.type === "search" && e.target.value) return;  // the browser clears the field
  else if (state.screen) tagsBack();
  else if (state.suggest) $("decideStop").click();
  else if (state.selected.size) clearSelection();
  else if (state.like) $("likeStop").click();
});

async function start() {
  try { await loadRoots(); restoreList(); await loadTags(); } catch (e) { /* the list below shows the error */ }
  await reload();
}
onConnection(() => { loadAgain(); return (state.items.length ? Promise.all([loadRoots(), loadTags()]) : refreshAll()).catch(() => {}); });
await start();
if (!(await afterLanguage()) && matchMedia("(pointer: fine)").matches) $("q").focus();
poll();
