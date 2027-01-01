// The page as the window of a program: the program knows that it is open, and it can be closed from here.
import { $, api, btn, confirmAsk, el, emptyState, fail, tr } from "/static/ui.js";

// While this stream is open, the program keeps running. The browser opens it again by itself.
const alive = new EventSource("/api/window");

export async function quit() {
  try {
    const { busy } = await api("/api/start");
    if (busy && !(await confirmAsk(tr("Да се затвори ли програмата?"), tr("Снимките още се обработват. Готовото се пази, а останалото ще продължи следващия път."), tr("Затвори"), "primary"))) return;
    await api("/api/quit", {});
  } catch (e) { return fail(e); }
  alive.close();
  window.close();  // a window of the program closes; a normal browser tab may refuse
  document.body.replaceChildren($("icons"), el("main", { className: "empty" }, emptyState({ icon: "power", title: tr("Галерията е затворена"), text: tr("Може да затворите и този прозорец.") })));
}
