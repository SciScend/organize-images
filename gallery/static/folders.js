// Choosing a folder on this computer. Does not depend on the gallery screen.
import { api, btn, busy, dialog, el, icon, photos, tr } from "/static/ui.js";

// Shows the dialog. `run(path)` gets the chosen folder; the dialog stays open until it
// finishes, and shows its error if it fails. `info` is a line under the list.
export function chooseFolder({ title = tr("Изберете папка"), action = tr("Избери"), working = tr("Момент..."), info = "", start = "", run }) {
  let here = null, asked = 0;
  const path = el("input", { className: "field", type: "text", "aria-label": tr("Път до папката"), spellcheck: false, autocomplete: "off" });
  const list = el("div", { className: "list", role: "group", "aria-label": tr("Подпапки") });
  const line = el("div", { className: "info small muted", role: "status" });
  const ok = btn({ label: action, kind: "primary", disabled: true });
  const say = (text, bad) => { line.textContent = text; line.classList.toggle("bad", !!bad); };

  async function open(p, focus) {
    const mine = ++asked;
    let data;
    try { data = await api("/api/folders?" + new URLSearchParams({ path: p })); }
    catch (e) { if (mine === asked) { say(e.message, true); if (!here) ok.disabled = false; } return false; }
    if (mine !== asked) return false;
    here = data; path.value = data.path; path.scrollLeft = path.scrollWidth; ok.disabled = false;
    const item = (name, text, to) => el("button", { type: "button", onclick: () => open(to, true) }, icon(name), text);
    list.replaceChildren(...[data.parent && item("corner-left-up", tr("Нагоре"), data.parent),
      ...data.folders.map((f) => item("folder", f.name, f.path))].filter(Boolean));
    if (!data.folders.length) list.append(el("p", { className: "none muted small" }, tr("Няма подпапки.")));
    list.scrollTop = 0;
    say([data.photos ? tr("Направо в нея: {photos}.", { photos: photos(data.photos) }) : "", info].filter(Boolean).join(" "));
    if (focus) (list.querySelector("button") || path).focus();
    return true;
  }
  async function choose() {
    const typed = path.value.trim();
    if (!typed) return path.focus();
    // a path typed by hand is checked first
    if ((!here || typed !== here.path) && !(await open(typed))) return path.focus();
    say("");
    await busy(ok, working, async () => {
      try { await run(here.path); d.close(); } catch (e) { say(e.message, true); }
    });
  }
  ok.onclick = choose;
  path.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); open(path.value.trim(), false); } });
  const d = dialog({ title, className: "picker", width: "560px",
    body: [el("div", { className: "path row" }, el("div", { className: "grow" }, path),
      btn({ label: tr("Отвори"), title: tr("Покажи папката от полето (Enter)"), onclick: () => open(path.value.trim(), false) })), el("div", { className: "frame" }, list), line],
    footer: [btn({ label: tr("Отказ"), kind: "quiet", onclick: () => d.close() }), ok] });
  open(start, true);
}
