// The start screen: choosing a folder, and waiting for it to open.
import { $, api, btn, confirmAsk, el, emptyState, fail, icon, number, photos } from "/static/ui.js";
import { chooseFolder } from "/static/folders.js";
import { quit } from "/static/program.js";

let waiting = location.hash === "#opening";  // opened with a folder: go on to the gallery when it is ready
let timer;
let onEnter = null, onEscape = null;  // the button for Enter when nothing has the focus; what Esc does
// Shows a new content. `focus` is the button that Enter should press.
function show(nodes, focus, escape = null) {
  $("screen").replaceChildren(...nodes.filter(Boolean));
  onEnter = focus.matches("button") ? focus : null; onEscape = escape;
  focus.focus();
}
const nameOf = (path) => path.slice(path.lastIndexOf("/") + 1) || path;
const placeOf = (path) => path.slice(0, path.lastIndexOf("/")) || "/";
// "replace" keeps no history, and only a window without history may close itself
const toGallery = () => location.replace("/");

// ---------------------------------------------------------------- which folder
async function choices() {
  let data;
  try { data = await api("/api/start"); }
  catch (e) { return problem("Папките не се заредиха", `${e.message}.`, [btn({ label: "Опитай пак", icon: "refresh-cw", kind: "primary", onclick: choices })]); }
  const { folders, last } = data, back = data.open ? toGallery : null;
  $("back").hidden = !back;
  if (!folders.length) {
    const first = btn({ label: "Избери папка", icon: "folder-open", kind: "primary", onclick: () => browse("") });
    return show([el("p", { className: "lead" }, "Добре дошли! Изберете папка със снимки. Файловете остават на мястото си и не се променят."), first], first);
  }
  const main = folders.find((f) => f.path === data.default), gone = folders.find((f) => f.path === last && !f.exists);
  const again = gone && btn({ label: "Провери пак", icon: "refresh-cw", small: true, onclick: choices });
  const others = folders.filter((f) => f !== main);
  const pick = btn({ label: "Избери друга папка", icon: "folder-plus", onclick: () => browse(main ? placeOf(main.path) : "") });
  const big = main && el("button", { type: "button", className: "main", title: gone ? null : "Отвори (Enter)", onclick: () => open(main.path) },
    icon("folder-open"), el("span", { className: "grow" }, el("span", { className: "name" }, nameOf(main.path)),
      el("span", { className: "where" }, placeOf(main.path)), el("span", { className: "where" }, photos(main.count))), icon("arrow-right"));
  // Enter opens the main folder, but not another one in the place of the missing one
  show([
    gone && el("div", { className: "note warn", role: "status" }, icon("triangle-alert"),
      el("div", { className: "grow" }, `Последната папка "${nameOf(gone.path)}" липсва. Ако е на друг диск, свържете го.`), again),
    big,
    others.length ? el("h2", { id: "othersTitle" }, main ? "Други папки" : "Познати папки") : null,
    others.length ? el("ul", { className: "known", "aria-labelledby": "othersTitle" }, others.map(row)) : null,
    pick], again || big || pick, back);
}
function row(f) {
  const inside = [icon("folder"), el("span", { className: "grow" }, el("span", { className: "name" }, nameOf(f.path)), el("span", { className: "where" }, placeOf(f.path))),
    f.exists ? el("span", { className: "n" }, photos(f.count)) : el("span", { className: "gone" }, "липсва")];
  return el("li", { title: f.path },
    f.exists ? el("button", { type: "button", className: "open", onclick: () => open(f.path) }, inside) : el("div", { className: "open" }, inside),
    btn({ icon: "x", kind: "quiet", small: true, title: `Премахни от списъка: ${f.path}`, onclick: () => forget(f) }));
}
async function forget(f) {
  if (!(await confirmAsk("Да се премахне ли папката от списъка?", `${f.path}\nФайловете не се изтриват, а таговете се пазят и се връщат, ако отворите папката пак.`, "Премахни"))) return;
  try { await api("/api/roots/remove", { path: f.path }); await choices(); } catch (e) { fail(e); }
}
function browse(start) {
  chooseFolder({ title: "Изберете папка със снимки", action: "Отвори тази папка", info: "Показват се и снимките от подпапките.", start, run: open });
}

// ---------------------------------------------------------------- opening
async function open(path) {
  try { await api("/api/open", { path }); } catch (e) { return problem("Папката не се отвори", `${e.message}.`, [toChoices("primary")]); }
  waiting = true; follow();
}
async function cancel() {
  clearTimeout(timer); waiting = false;
  if (location.hash) history.replaceState(null, "", location.pathname);
  try { await api("/api/open/cancel", {}); } catch (e) { fail(e); }
  await choices();
}
const toChoices = (kind = "") => btn({ label: "Избери друга папка", icon: "folder", kind, onclick: cancel });
function problem(title, text, actions) {
  show([el("div", { className: "problem", role: "alert" }, emptyState({ icon: "triangle-alert", title, text, actions }))], actions[0], cancel);
}
let bar, line;
function working(s) {
  if (!bar || !bar.isConnected) {
    bar = el("div", { className: "progress wait", role: "progressbar", "aria-label": "Намерени снимки", "aria-valuemin": 0 }, el("i"));
    line = el("p", { className: "muted" });
    // the focus is not on the button: a second Enter must not cancel what the first one started
    const box = el("div", { className: "working", tabIndex: -1 }, el("h2", {}, `Отваряне на "${s.name}"`), bar, line, btn({ label: "Отказ", title: "Отказ (Esc)", onclick: cancel }));
    show([box], box, cancel);
  }
  bar.classList.toggle("wait", !s.total);
  bar.firstElementChild.style.width = s.total ? `${(100 * s.done) / s.total}%` : "";
  if (s.total) { bar.setAttribute("aria-valuemax", s.total); bar.setAttribute("aria-valuenow", s.done); }
  line.textContent = s.total ? `Прегледани ${number(s.done)} от ${number(s.total)} снимки` : "Търсене на снимки...";
}
// asks how far the folder is, until it is ready or failed
async function follow() {
  clearTimeout(timer);
  let s;
  try { s = await api("/api/open"); }
  catch (e) { return problem("Няма връзка с програмата", "Затворете прозореца и я пуснете пак.", [btn({ label: "Опитай пак", icon: "refresh-cw", kind: "primary", onclick: follow })]); }
  if (s.state === "scanning") { $("back").hidden = true; working(s); timer = setTimeout(follow, 200); return; }
  if (s.state === "error") {
    return problem("Папката не се отвори", s.message, [btn({ label: "Опитай пак", icon: "refresh-cw", onclick: () => open(s.path) }), toChoices("primary")]);
  }
  if (s.state === "ready" && waiting) return toGallery();
  waiting = false;
  await choices();
}

$("back").onclick = toGallery;
$("quit").onclick = quit;
document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;
  if (e.key === "Escape" && onEscape) onEscape();
  // after a click on an empty place nothing has the focus, but Enter must still work
  if (e.key === "Enter" && document.activeElement === document.body && onEnter) onEnter.click();
});
await follow();
