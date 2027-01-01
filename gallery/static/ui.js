// Shared helpers and components. The look of each one is in ui.css, the rules in docs/ui-design.md.

export const $ = (id) => document.getElementById(id);

// el("button", { className: "btn", "aria-label": "...", onclick: f }, child, child)
export function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k in e && k !== "list") e[k] = v; else e.setAttribute(k, v === true ? "" : v);
  }
  e.append(...kids.flat().filter((k) => k != null && k !== false));
  return e;
}

// The symbols of icons.svg are in the page itself (server.py), so an icon needs no request.
const SVG = "http://www.w3.org/2000/svg";
export function icon(name, cls = "") {
  const s = document.createElementNS(SVG, "svg"), u = document.createElementNS(SVG, "use");
  s.setAttribute("class", `icon ${cls}`.trim()); s.setAttribute("aria-hidden", "true");
  u.setAttribute("href", `#i-${name}`);
  s.append(u);
  return s;
}

// A button with an icon, a label, or both. Without a label, `title` is its name for screen readers.
export function btn({ label, icon: name, kind = "", title, small, ...props }) {
  const cls = ["btn", kind, small && "s", !label && "only"].filter(Boolean).join(" ");
  return el("button", { type: "button", className: cls, title, "aria-label": label ? null : title, ...props },
    name && icon(name, props.disabled && name === "loader-circle" ? "spin" : ""), label);
}

// ---------------------------------------------------------------- server
export async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  let res;
  try { res = await fetch(path, opt); }
  catch (e) {
    window.dispatchEvent(new CustomEvent("connection", { detail: false }));
    throw Object.assign(new Error("Няма връзка с галерията"), { offline: true });
  }
  window.dispatchEvent(new CustomEvent("connection", { detail: true }));
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Сървърът върна грешка ${res.status}`);
  return data;
}

// ---------------------------------------------------------------- messages
const toastBox = el("div", { className: "toast", role: "status" });
let toastTimer;
// toast("Готово"), toast("Изтрито", { action: "Отмени", run: undo })
export function toast(msg, { ms = 2600, action, run } = {}) {
  // an open dialog makes everything outside it inactive, so the message goes inside
  const host = [...document.querySelectorAll("dialog[open]")].pop() || document.body;
  if (toastBox.parentNode !== host) host.append(toastBox);
  const hide = () => toastBox.replaceChildren();
  toastBox.replaceChildren(el("span", {}, msg));
  if (action) toastBox.append(el("button", { type: "button", onclick: () => { hide(); run(); } }, action));
  clearTimeout(toastTimer); toastTimer = setTimeout(hide, action ? Math.max(ms, 7000) : ms);
}
export function fail(e) {
  const bar = $("offline");  // the red line of the gallery says the same, when it can be seen
  if (e.offline && bar && !bar.closest("[inert]") && bar.checkVisibility() && !document.querySelector("dialog[open]")) return;
  toast(e.message, { ms: 5000 });
}

export function note(text, kind = "", name = kind ? "triangle-alert" : "info") {
  return el("div", { className: `note ${kind}`.trim() }, icon(name), el("div", {}, text));
}
export function emptyState({ icon: name, title, text, actions = [] }) {
  return [icon(name, "l"), el("h2", {}, title), text && el("p", {}, text), actions.length ? el("div", { className: "row" }, actions) : null].filter(Boolean);
}

// ---------------------------------------------------------------- dialogs
// A dialog that is built, shown once and thrown away. `body` and `footer` are lists of nodes.
export function dialog({ title, body = [], footer = [], width, className = "", onclose }) {
  const id = `dlg${Math.random().toString(36).slice(2)}`;
  const d = el("dialog", { className: `dialog ${className}`.trim(), "aria-labelledby": id },
    el("header", {}, el("h2", { id }, title), btn({ icon: "x", kind: "quiet", title: "Затвори (Esc)", onclick: () => d.close() })),
    el("div", { className: "body" }, body), footer.length ? el("footer", {}, footer) : null);
  if (width) d.style.setProperty("--dialog-w", width);
  d.addEventListener("close", () => { if (d.contains(toastBox)) document.body.append(toastBox); d.remove(); if (onclose) onclose(); });
  document.body.append(d);
  d.showModal();
  return d;
}
// Asks a question. Gives the value of the pressed button, or null when closed without an answer.
//   await ask({ title, text, buttons: [{ label, value, kind }] })
export function ask({ title, text, buttons }) {
  return new Promise((done) => {
    let answer = null, d;
    const make = (b) => btn({ label: b.label, kind: b.kind || "", autofocus: b.focus, onclick: () => { answer = b.value; d.close(); } });
    d = dialog({ title, body: [el("p", {}, text)], footer: buttons.map(make), onclose: () => done(answer) });
  });
}
export async function confirmAsk(title, text, label, kind = "danger") {
  return !!(await ask({ title, text, buttons: [{ label: "Отказ", value: false, kind: "quiet", focus: true }, { label, value: true, kind }] }));
}

// Runs a slow action from a button: it shows a spinner and cannot be pressed twice.
export async function busy(button, label, fn) {
  const old = [...button.childNodes];
  button.disabled = true;
  button.replaceChildren(icon("loader-circle", "spin"), ...(button.classList.contains("only") ? [] : [label]));
  try { return await fn(); }
  catch (e) { fail(e); }
  finally { button.disabled = false; button.replaceChildren(...old); }
}

// "Choose all", which becomes "choose none" when everything is chosen.
export function allButton(button, on, none = "Откажи избора", all = "Избери всички") {
  if (button.querySelector(".spin")) return;  // it is loading the rest
  const label = on ? none : all;
  button.replaceChildren(icon(on ? "square-check" : "square"), el("span", {}, label));
  button.title = label; button.setAttribute("aria-label", label);  // the words are hidden in a narrow window
}

// ---------------------------------------------------------------- tags
const SOURCE = { auto: "разпознато от модела", folder: "от името на папката", text: "по текста на снимката", file: "от файла с текста" };
export const sourceText = (info) => (info ? info.note || SOURCE[info.source] || "" : "");
export const percent = (info) => (info && info.score != null ? Math.round(info.score * 100) : null);
// The number of a photo says how well a word fits it. The one of a document is the measured chance that the tag is right.
export const isLow = (info) => (info.source === "auto" ? percent(info) < 65 : !info.sure);
export const chanceText = (info) => `Увереност ${percent(info)}%${!isLow(info) ? "" : info.source === "auto" ? ", ниска" : ", за проверка"}`;
// tag("вила", { suggest, info, count, onMain, mainTitle, onOk, okTitle, onRemove, removeTitle })
export function tag(name, o = {}) {
  const pct = percent(o.info);
  const inner = [el("span", { className: "name" }, name),
    pct != null && el("span", { className: "n" + (isLow(o.info) ? " low" : "") }, `${pct}%`),
    o.count != null && el("span", { className: "n" }, String(o.count))];
  const title = [o.suggest && o.info && `Предложение: ${sourceText(o.info)}`, pct != null && chanceText(o.info), o.mainTitle]
    .filter(Boolean).join("\n");
  const act = (name2, t, run, key) => el("button", { type: "button", className: "act", title: t, "aria-label": `${t}: ${name}`, "data-key": `${key}:${name}`, onclick: run }, icon(name2, "s"));
  return el("span", { className: "tag" + (o.suggest ? " suggest" : ""), title: title || name },
    o.onMain ? el("button", { type: "button", className: "main", "aria-label": `${o.mainTitle}: ${name}`, "data-key": `main:${name}`, onclick: o.onMain }, inner)
      : el("span", { className: "main" }, inner),
    o.onOk && act("check", o.okTitle || "Потвърди", o.onOk, "ok"),
    o.onRemove && act("x", o.removeTitle || "Махни", o.onRemove, "no"));
}
// A repainted list loses the focus. This finds the same button again, or the nearest one that makes sense.
export function keepFocus(box, paint, fallback) {
  const old = box.contains(document.activeElement) ? document.activeElement : null;
  const key = old && old.dataset.key, all = old ? [...box.querySelectorAll("[data-key]")] : [];
  const kind = key && key.split(":")[0];
  const at = old ? all.filter((b) => b.dataset.key.startsWith(kind + ":")).indexOf(old) : -1;
  const fresh = paint() || box;
  if (!old) return;
  const now = [...fresh.querySelectorAll("[data-key]")];
  const same = now.filter((b) => key && b.dataset.key.startsWith(kind + ":"));
  const next = now.find((b) => b.dataset.key === key) || same[Math.min(at, same.length - 1)] || (fallback && fallback());
  if (next) next.focus({ preventScroll: true });
}

// ---------------------------------------------------------------- words
export const number = (n) => n.toLocaleString("bg-BG");
export const plural = (n, one, many) => (n === 1 ? `1 ${one}` : `${number(n)} ${many}`);
export const bytesText = (n) => (n < 1e6 ? `${Math.max(1, Math.round(n / 1e3))} KB` : n < 1e8 ? `${(n / 1e6).toLocaleString("bg-BG", { maximumFractionDigits: 1 })} MB`
  : `${(n / 1e9).toLocaleString("bg-BG", { maximumFractionDigits: 1 })} GB`);
export const photos = (n) => plural(n, "снимка", "снимки");
export const nameOf = (path) => path.slice(path.lastIndexOf("/") + 1) || path;
export const placeOf = (path) => path.slice(0, path.lastIndexOf("/")) || "/";
// where a folder is, cut in front: the end is what tells two folders apart
export function shortPlace(path) {
  const place = placeOf(path), parts = place.split("/").filter(Boolean);
  return parts.length > 2 ? `.../${parts.slice(-2).join("/")}` : place;
}
// a message of the server may or may not end with a dot
export const sentence = (text) => (/[.!?]$/.test(text) ? text : `${text}.`);
export const quoted = (text) => (text.includes('"') ? text : `"${text}"`);
// "2023-08-20 18:00:00"; at midnight only the day is known
const DAY = { day: "numeric", month: "long", year: "numeric" };
const day = new Intl.DateTimeFormat("bg-BG", DAY), moment = new Intl.DateTimeFormat("bg-BG", { ...DAY, hour: "2-digit", minute: "2-digit" });
export function dateText(text) {
  const d = new Date((text || "").replace(" ", "T"));
  return isNaN(d) ? text : (text.endsWith("00:00:00") ? day : moment).format(d);
}
// two phones may both have a folder "Camera": then the folder around it is a part of the name
export function folderNames(paths) {
  const names = paths.map(nameOf);
  return names.map((n, i) => (names.indexOf(n) === names.lastIndexOf(n) ? n : `${nameOf(placeOf(paths[i]))}/${n}`));
}
export const splitTags = (s) => s.split(/[,;]/).map((x) => x.trim()).filter(Boolean);
const memory = (where) => ({  // private windows may refuse it
  get(k) { try { return window[where].getItem(k); } catch (e) { return null; } },
  set(k, v) { try { window[where].setItem(k, v); } catch (e) { /* not kept */ } },
});
export const store = memory("localStorage"), session = memory("sessionStorage");  // for good, and until the window is closed
