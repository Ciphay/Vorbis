// Power menu (07 section 3.2 and 11.4), ONE component for both places: above the icon in the
// Control Center (placement "bottom") and below the icon in the Home header ("top").
// Below the entries is the explanation of the focused entry (items[].note from the core).
// The entries come from power.menu. Confirmations per plan E44, never twice:
//   entry with confirm    the page asks with exactly this sentence (it names running games,
//                          installations …) and calls power.do {confirmed: true}
//   entry without confirm  power.do {confirmed: false}: the core asks itself, in case something
//                          has come up against it in the meantime
// After the choice the page fetches power.menu again: if an installation starts between opening the menu and the choice,
// the confirmation names it (otherwise it would be lost unasked with confirmed: true).
// If the action ends apps, a notice stands over everything until the end (components/ending.js); if
// an app is running, Home takes over (handToHome, event ui.open "power-ending").
// E107: the last entry "Sleep timer" executes nothing: Cross opens a choice
// (components/picker.js, current value marked) and sets the timer through power.timer.
import { h, icon, cssMs } from "../core/dom.js";
import { call, role } from "../core/bridge.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { confirm } from "../components/dialog.js";
import { openLayer } from "../components/layer.js";
import { openEnding, hasEnding } from "../components/ending.js";
import { openPicker } from "../components/picker.js";

// Restarting the machine and restarting only the UI carry different icons
export const POWER_ICONS = { suspend: "moon", off: "power", reboot: "restart", desktop: "desktop", "restart-session": "restart-screen", "sleep-timer": "clock" };

// E107: choice of the sleep timer; minutes like power.TIMER_CHOICES (the core sends them as choices)
export const TIMER_ID = "sleep-timer";
const TIMER_CHOICES = [0, 15, 30, 60, 90, 120];

// Options of the choice: "Off", "In 15 minutes" …; the remaining time stands at the current value (note from the core)
export function timerOptions(item) {
  const timer = item && item.timer;
  const current = timer && timer.until ? Number(timer.minutes) || 0 : 0;
  const choices = Array.isArray(item && item.choices) && item.choices.length ? item.choices : TIMER_CHOICES;
  const options = choices.map((m) => ({ value: m, label: m ? fmt(S.timerIn, { n: m }) : S.timerOff,
    note: m && m === current ? String(item.note || "") : "" }));
  return { options, value: current };
}

// Cross on "Sleep timer": true if a value was set
async function pickTimer(item, anchor, fail) {
  const { options, value } = timerOptions(item);
  const minutes = await openPicker({ options, value, anchor });
  if (minutes === undefined) return false;
  try {
    await call("power.timer", { minutes });
    return true;
  } catch (e) {
    if (fail) fail(e);
    return false;
  }
}

// Shows the menu; returns the chosen id or null
function choose(menu, anchor, placement, fail) {
  return new Promise((resolve) => {
    let result = null;
    const note = h("div.power-note");
    const list = h("div.power-items");
    const style = { right: Math.max(0, innerWidth - anchor.right) + "px" };
    const panel = h("div.menu.menu-power" + (placement === "top" ? ".is-top" : ""), { "data-bounds": true, style }, list, note);
    const items = (menu.items || []).filter((it) => it && it.id);
    for (const item of items) {
      const off = item.enabled === false;
      const node = h("div.menu-item" + (off ? ".is-off" : ""), { "data-focus": !off, dataset: { id: item.id } },
        icon(POWER_ICONS[item.id] || "power"),
        h("span", { text: item.label || item.id }),
        // disabled: the reason stands right next to it (the row never gets focus)
        off && item.note ? h("small", { text: item.note }) : null);
      node.addEventListener("press", () => {
        if (item.id === TIMER_ID) {
          // E107: choice above the menu; it closes only after setting (Circle: back into the menu)
          pickTimer(item, node, fail).then((done) => { if (done && !layer.closed) { result = item.id; layer.close(); } });
          return;
        }
        result = item.id;
        layer.close();
      });
      list.append(node);
    }
    // Explanation of the focused entry; otherwise whatever is still working (power.menu.busy)
    const paint = (id) => {
      const item = items.find((it) => it.id === id);
      note.textContent = (item && item.enabled !== false && item.note) || (menu.busy && menu.busy[0]) || menu.warning || "";
      note.classList.toggle("is-empty", !note.textContent);
    };
    list.addEventListener("nav-focus", (e) => paint(e.target.closest(".menu-item").dataset.id));
    const layer = openLayer({
      panel, name: "menu", cls: placement === "top" ? "" : "is-clear",
      onPad: (b, ev) => {
        if (b === "options" && !ev.repeat) { layer.close(); return true; }
        return false;
      },
      onClose: () => resolve(result),
    });
    const first = list.querySelector(".menu-item.is-focus");
    paint(first ? first.dataset.id : null);
  });
}

async function freshItem(id, old) {
  try {
    const menu = (await call("power.menu")) || {};
    return (menu.items || []).find((it) => it.id === id) || old;
  } catch (e) {
    return old;
  }
}

// Runs an action: confirmation (sentence from the core), notice until the end, power.do.
// opts: fail(e); ask(item) -> {title, text, ok} | null: own confirmation when the core has none
// sentence (e.g. desktop mode from the hub). Returns true if the
// action was executed.
export async function runPowerAction(id, item, { fail, ask } = {}) {
  item = await freshItem(id, item || { id });
  let confirmed = false;
  const question = item.confirm || (ask ? ask(item) : null);
  if (question) {
    const yes = await confirm({ title: question.title || item.label, text: question.text || "", ok: question.ok || item.label, cancel: question.cancel || S.cancel });
    if (!yes) return false;
    confirmed = true;
  }
  // Actions that end apps (power.menu endsApps) or leave the console: notice over everything
  const ends = hasEnding(id) && item.endsApps !== false;
  if (ends && await handToHome(id, confirmed)) return true;
  return execute(id, confirmed, ends ? openEnding(id, {}) : null, fail);
}

async function execute(id, confirmed, ending, fail) {
  try {
    const result = await call("power.do", { id, confirmed });
    // {ok: false, cancelled: true}: the core's confirmation was declined
    if (result && result.ok === false) { if (ending) ending.close(); return false; }
    // Executed. In real operation the machine now shuts down or Home ends; if everything
    // stays up (test mode: only writes.log), the notice releases again after a short time.
    if (ending) await new Promise((r) => setTimeout(r, cssMs("--t-ending-hold")));
    if (ending) ending.close();
    return true;
  } catch (e) {
    if (ending) ending.close();
    if (fail) fail(e);
    return false;
  }
}

// Control Center over an app: when the core closes the app it takes the view with it (it belongs
// to the app); the notice disappeared and Home was operable again until the end (walkthrough,
// photo 61). So Home takes over: ui.open brings it forward, the overlay closes, the notice stands there
// until the end and Home calls power.do (finishInHome). If the core does not know ui.open
// (BadRequest, unknown method), everything stays in the overlay as before.
async function handToHome(id, confirmed) {
  if (role !== "overlay" || !(store.state.running || []).length) return false;
  try {
    await call("ui.open", { screen: "power-ending", params: { id, confirmed } });
    return true;
  } catch (e) {
    return false;
  }
}

// Home-Seite, Ereignis ui.open {screen: "power-ending", params: {id, confirmed}} (siehe handToHome)
export function finishInHome(params, { fail } = {}) {
  const id = params && params.id;
  if (!hasEnding(id)) return Promise.resolve(false);
  return execute(id, params.confirmed === true, openEnding(id, {}), fail);
}

// anchor: position of the power icon; placement "bottom" (Control Center) or "top" (Home).
// Returns true if an action was triggered (the Control Center then closes); errors are reported by fail(e).
export async function openPowerMenu({ anchor, fail, placement = "bottom" }) {
  let menu;
  try {
    menu = (await call("power.menu")) || {};
  } catch (e) {
    fail(e);
    return false;
  }
  if (!(menu.items || []).length) { fail({ message: S.powerMenuFailed }); return false; }
  const id = await choose(menu, anchor, placement, fail);
  if (!id) return false;
  if (id === TIMER_ID) return true;           // E107: already set (power.timer), nothing to execute
  const item = (menu.items || []).find((it) => it.id === id) || { id };
  return runPowerAction(id, item, { fail });
}

// Switch to desktop mode for the whole session (side button in the hub of the "Desktop" app): always with
// confirmation (07 11.7), with the core's sentence if it has one
export function switchToDesktopMode({ fail } = {}) {
  return runPowerAction("desktop", null, {
    fail,
    ask: (it) => ({ title: fmt(S.powerConfirmTitle, { label: it.label || S.desktopModeLabel }), text: S.desktopModeText, ok: it.label || S.desktopModeLabel }),
  });
}
