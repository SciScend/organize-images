// The start screen: choosing the folders to open, and waiting for them to open.
import { $, api, btn, confirmAsk, el, emptyState, fail, focusLanguage, folderNames, icon, languageButtons, nameOf, number, photos, placeOf, plural, sentence, session, shortPlace, tr } from "/static/ui.js";
import { chooseFolder } from "/static/folders.js";
import { quit } from "/static/program.js";

const kept = session.take("start");  // what was here before the language was changed
let waiting = location.hash === "#opening" || !!kept?.waiting;  // opened with a folder: go on to the gallery when it is ready
let timer;
let onEnter = null, onEscape = null;  // the button for Enter when nothing has the focus; what Esc does
let ticked = kept?.ticked && new Set(kept.ticked);   // the paths of the chosen folders, null until the first list comes
const added = kept?.added || [];    // chosen from the disk here, not known to the program yet
// Shows a new content. `focus` is the button that Enter should press.
function show(nodes, focus, escape = null) {
  $("screen").replaceChildren(...nodes.filter(Boolean));
  onEnter = focus.matches("button") ? focus : null; onEscape = escape;
  focus.focus();
}
const isUnder = (path, root) => path.startsWith(root.replace(/\/$/, "") + "/");
// "replace" keeps no history, and only a window without history may close itself
const toGallery = () => location.replace("/");

// ---------------------------------------------------------------- which folders
async function choices() {
  let data;
  try { data = await api("/api/start"); }
  catch (e) { return problem(tr("Папките не се заредиха"), sentence(e.message), [btn({ label: tr("Опитай пак"), icon: "refresh-cw", kind: "primary", onclick: choices })]); }
  const { last } = data, back = data.open.length ? toGallery : null;
  const known = new Set(data.folders.map((f) => f.path));
  const folders = [...data.folders, ...added.filter((p) => !known.has(p)).map((path) => ({ path, count: null, exists: true }))];
  $("back").hidden = !back;
  if (!folders.length) {
    ticked = null;
    const first = btn({ label: tr("Избери папка"), icon: "folder-open", kind: "primary", onclick: () => browse("", open) });
    return show([el("p", { className: "lead" }, tr("Добре дошли! Изберете папка със снимки. Файловете остават на мястото си и не се променят.")), first], first);
  }
  ticked = new Set((ticked ? [...ticked] : data.default).filter((p) => folders.some((f) => f.path === p)));
  const gone = folders.filter((f) => last.includes(f.path) && !f.exists), lost = gone.length && gone.length === last.length;
  const again = gone.length ? btn({ label: tr("Провери пак"), icon: "refresh-cw", small: true, onclick: choices }) : null;
  const chosen = () => folders.filter((f) => ticked.has(f.path));
  const pick = btn({ label: tr("Добави друга папка"), icon: "folder-plus", onclick: () => browse(chosen().length ? placeOf(chosen()[0].path) : "", add) });
  // the big button opens what is ticked; it changes with every tick
  const big = el("button", { type: "button", className: "main", onclick: () => open(chosen().map((f) => f.path)) });
  const count = el("span", { className: "muted small", role: "status" });
  const paint = () => {
    const now = chosen(), there = now.filter((f) => f.exists), one = there.length === 1;
    big.disabled = !there.length;
    big.title = big.disabled || lost ? "" : tr("Отвори (Enter)");
    big.replaceChildren(icon("folder-open"), el("span", { className: "grow" },
      el("span", { className: "name" }, !there.length ? tr("Отметнете папка") : one ? nameOf(there[0].path) : plural(there.length, "Отвори {n} папка|Отвори {n} папки")),
      there.length ? el("span", { className: "where" }, one ? placeOf(there[0].path) : folderNames(there.map((f) => f.path)).join(", ")) : null,
      there.length ? el("span", { className: "where" }, howMany(there)) : null), icon("arrow-right"));
    const have = folders.filter((f) => f.exists).length, lack = folders.length - have;
    count.textContent = folders.length > 1 ? `${tr("{n} от {all} отметнати", { n: number(there.length), all: number(have) })}${lack ? `, ${plural(lack, "{n} липсва|{n} липсват")}` : ""}` : "";
  };
  paint();
  const tick = (f, on) => { if (on) ticked.add(f.path); else ticked.delete(f.path); paint(); };
  // one folder that is there needs no list, and without any that is there nothing can be opened
  const names = folderNames(folders.map((f) => f.path));
  const list = folders.length > 1 || big.disabled, any = folders.some((f) => f.exists);
  // Enter opens the ticked folders, but not another one in the place of the missing ones
  show([
    gone.length ? el("div", { className: "note warn", role: "status" }, icon("triangle-alert"),
      el("div", { className: "grow" }, gone.length > 1 ? tr("Липсват папки, които сте избрали: {names}. Ако са на друг диск, свържете го.", { names: folderNames(gone.map((f) => f.path)).join(", ") })
        : (last.length > 1 ? tr('Папката "{name}" липсва. Ако е на друг диск, свържете го.', { name: nameOf(gone[0].path) })
          : tr('Последната папка "{name}" липсва. Ако е на друг диск, свържете го.', { name: nameOf(gone[0].path) }))), again) : null,
    any && big,
    list ? el("div", { className: "head" }, el("h2", { id: "foldersTitle" }, tr("Папки")), count) : null,
    list ? el("ul", { className: "known", "aria-labelledby": "foldersTitle" }, folders.map((f, i) => row(f, names[i], tick))) : null,
    list && any ? el("p", { className: "muted small" }, tr("Отметнете няколко папки, за да ги отворите заедно. Клик върху името отваря само тази папка.")) : null,
    pick], lost ? again : big.disabled ? pick : big, back);
  onEnter = lost ? again : big;
}
// every photo once, also when a folder is inside another one
function howMany(there) {
  const outer = there.filter((f) => f.count != null && !there.some((o) => o.count != null && isUnder(f.path, o.path)));
  const fresh = there.filter((f) => f.count == null).length;
  return [outer.length ? photos(outer.reduce((n, f) => n + f.count, 0)) : "", fresh ? plural(fresh, "{n} нова папка|{n} нови папки") : ""].filter(Boolean).join(` ${tr("и")} `);
}
function row(f, name, tick) {
  const inside = [icon("folder"), el("span", { className: "grow" }, el("span", { className: "name" }, name), el("span", { className: "where" }, shortPlace(f.path))),
    !f.exists ? el("span", { className: "gone" }, tr("липсва")) : el("span", { className: "n" }, f.count == null ? tr("нова") : photos(f.count))];
  const box = el("input", { type: "checkbox", checked: ticked.has(f.path), "aria-label": tr("Избери {name}", { name: f.path }), onchange: () => tick(f, box.checked) });
  return el("li", { title: f.path }, el("label", { className: "tick" }, box),
    f.exists ? el("button", { type: "button", className: "open", title: tr("Отвори само тази папка: {path}", { path: f.path }), onclick: () => open([f.path]) }, inside) : el("div", { className: "open" }, inside),
    btn({ icon: "x", kind: "quiet", small: true, title: tr("Премахни от списъка: {path}", { path: f.path }), onclick: () => forget(f) }));
}
function drop(path) {
  ticked.delete(path);
  if (added.includes(path)) added.splice(added.indexOf(path), 1);
}
async function forget(f) {
  if (f.count == null) { drop(f.path); return choices(); }  // the program does not know it yet
  if (!(await confirmAsk(tr("Да се премахне ли папката от списъка?"), `${f.path}\n${tr("Файловете не се изтриват, а таговете се пазят и се връщат, ако отворите папката пак.")}`, tr("Премахни")))) return;
  try { await api("/api/roots/remove", { path: f.path }); drop(f.path); await choices(); } catch (e) { fail(e); }
}
// a folder from the disk joins the ticked ones; the very first one opens at once
function browse(start, run) {
  const first = run === open;
  chooseFolder({ title: tr("Изберете папка със снимки"), action: first ? tr("Отвори тази папка") : tr("Добави тази папка"), info: tr("Показват се и снимките от подпапките."), start,
    run: (path) => run(first ? [path] : path) });
}
function add(path) {
  if (!added.includes(path)) added.push(path);
  ticked.add(path);
  setTimeout(choices);  // after the dialog is closed, so that the big button can take the focus
}

// ---------------------------------------------------------------- opening
async function open(paths) {
  try { await api("/api/open", { paths }); } catch (e) { return problem(tr("Папката не се отвори"), sentence(e.message), [toChoices("primary")]); }
  waiting = true; follow();
}
async function cancel() {
  clearTimeout(timer); waiting = false;
  if (location.hash) history.replaceState(null, "", location.pathname);
  try { await api("/api/open/cancel", {}); } catch (e) { fail(e); }
  await choices();
}
const toChoices = (kind = "") => btn({ label: tr("Избери друга папка"), icon: "folder", kind, onclick: cancel });
function problem(title, text, actions) {
  show([el("div", { className: "problem", role: "alert" }, emptyState({ icon: "triangle-alert", title, text, actions }))], actions.find((b) => b.classList.contains("primary")), cancel);
}
let bar, line;
function working(s) {
  if (!bar || !bar.isConnected) {
    bar = el("div", { className: "progress wait", role: "progressbar", "aria-label": tr("Намерени снимки"), "aria-valuemin": 0 }, el("i"));
    line = el("p", { className: "muted" });
    // the focus is not on the button: a second Enter must not cancel what the first one started
    const box = el("div", { className: "working", tabIndex: -1 }, el("h2", {}, s.paths.length > 1 ? tr("Отваряне на {name}", { name: s.name }) : tr('Отваряне на "{name}"', { name: s.name })), bar, line,
      btn({ label: tr("Отказ"), title: tr("Отказ (Esc)"), onclick: cancel }));
    show([box], box, cancel);
  }
  bar.classList.toggle("wait", !s.total);
  bar.firstElementChild.style.width = s.total ? `${(100 * s.done) / s.total}%` : "";
  if (s.total) { bar.setAttribute("aria-valuemax", s.total); bar.setAttribute("aria-valuenow", s.done); }
  line.textContent = s.total ? tr("Прегледани {done} от {total} снимки", { done: number(s.done), total: number(s.total) }) : tr("Търсене на снимки...");
}
// asks how far the folders are, until they are ready or failed
async function follow() {
  clearTimeout(timer);
  let s;
  try { s = await api("/api/open"); }
  catch (e) { return problem(tr("Няма връзка с програмата"), tr("Затворете прозореца и я пуснете пак."), [btn({ label: tr("Опитай пак"), icon: "refresh-cw", kind: "primary", onclick: follow })]); }
  if (s.state === "scanning") { $("back").hidden = true; working(s); timer = setTimeout(follow, 200); return; }
  if (s.state === "error") {
    return problem(s.paths.length > 1 ? tr("Папките не се отвориха") : tr("Папката не се отвори"), s.message,
      [btn({ label: tr("Опитай пак"), icon: "refresh-cw", onclick: () => open(s.paths) }), toChoices("primary")]);
  }
  if (s.state === "ready" && waiting) return toGallery();
  waiting = false;
  await choices();
}

languageButtons(() => session.set("start", JSON.stringify({ waiting, ticked: ticked && [...ticked], added })));
$("back").onclick = toGallery;
$("quit").onclick = quit;
document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;
  if (e.key === "Escape" && onEscape) onEscape();
  // after a click on an empty place nothing has the focus, but Enter must still work; a tick has no Enter of its own
  if (e.key === "Enter" && (document.activeElement === document.body || e.target.type === "checkbox") && onEnter && !onEnter.disabled) onEnter.click();
});
await follow();
if (kept) focusLanguage();
