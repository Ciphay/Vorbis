// Role overlay: a transparent page above the game or Home (blueprint E6). It always shows
// at most one view (Control Center, on-screen keyboard, confirmation, hint) plus
// notifications at the top right and hint cards. Python opens with the event
// overlay.open {view, params, serial}; the page reports with overlay.close {view, serial} when
// it is done on its own (circle, PS, choice made).
import { after, enter } from "../core/dom.js";
import { on, notify } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { endingShown } from "../components/ending.js";
import { createControlCenter } from "./control-center.js";
import { createOsk } from "./osk.js";
import { createScreens } from "./screens.js";
import { createConfirm, createDisconnected, createQuitProgress, createSaver, createWeb } from "./notices.js";

let host = null;
const stack = [];            // the core's views, bottom to top: the top one is operable, those below stay alive with their state

const VIEWS = { cc: createControlCenter, screens: createScreens, osk: createOsk, web: createWeb, confirm: createConfirm, disconnected: createDisconnected, "quit-progress": createQuitProgress, saver: createSaver };
// Views without a sound on opening: hints that appear on their own
const SILENT = new Set(["disconnected", "quit-progress", "saver"]);

function top() { return stack[stack.length - 1] || null; }

// ---------------------------------------------------------------- Management
function remove(item, animate) {
  if (!item) return;
  if (top() === item) nav.popScope(item.scope); else nav.dropScope(item.scope);
  const at = stack.indexOf(item);
  if (at >= 0) stack.splice(at, 1);
  document.dispatchEvent(new Event("couch-screen-change"));   // close open menus and dialogs
  if (item.view.destroy) item.view.destroy();
  item.el.classList.add("is-leave");
  item.el.inert = true;
  if (animate) after("--t-overlay-out", () => item.el.remove()); else item.el.remove();
  const below = top();
  if (below) below.el.inert = false;
}

// The page closed a view on its own: tell Python as soon as it has faded
// out. With the name and the serial number from overlay.open: if the message is already
// on its way while Python reopens a view of the same name (PS twice in quick
// succession), it closes only the old one.
function closedByPage(name, serial) {
  console.info("OVTRACE page closedByPage " + name + " serial=" + serial);
  notify("overlay.closing", { ms: 180 });          // the core fades out the blur together with the animation
  // Always reported, also with another view below (the Control Center closed over Settings): the core answers by showing the one below
  // again. A late report is harmless: the core only closes its top view when the name and the serial number match.
  after("--t-overlay-out", () => { notify("overlay.close", { view: name, serial }); });
}

function open(name, params = {}, serial = null) {
  console.info("OVTRACE page open " + name + " serial=" + serial + " stack=" + stack.map((i) => i.name).join(","));
  const make = VIEWS[name];
  if (!make) { console.error("overlay.open: unknown view " + name); return; }
  const key = JSON.stringify(params || {});
  const known = serial === null ? null : stack.find((i) => i.serial === serial);
  if (known) {
    // Same view again: only take over new values (progress ring)
    if (known === top() && name === "quit-progress" && known.view.set) { known.view.set(params.progress); return; }
    // The core shows a view that is already here (the one above it closed): whatever lay above it goes, it keeps its state
    while (top() !== known) remove(top(), false);
    known.el.inert = false;
    if (known.key === key) return;
    remove(known, false);                         // new details: build it anew
  }
  const item = { name, serial, key, view: null, scope: null, el: null, id: String(params.id || "") };
  const api = {
    isActive: () => top() === item,
    // The page closes on its own: first fade out, then tell Python
    close() {
      if (!stack.includes(item)) return;
      if (top() !== item) { remove(item, false); return; }      // something lies above it already: it just goes
      if (!item.view.quiet) sound.play("overlay-close");
      remove(item, true);
      closedByPage(name, item.serial);
    },
  };
  const below = top();
  try {
    item.view = make(params || {}, api);
  } catch (e) {
    // A broken view must not leave the overlay open and unusable
    console.error("overlay.open " + name + ": " + (e && e.stack || e));
    notify("overlay.close", { view: name, serial });
    return;
  }
  if (below) below.el.inert = true;
  stack.push(item);
  item.el = item.view.el;
  item.el.classList.add("ov-view");
  item.el.dataset.view = name;
  host.append(item.el);
  enter(item.el);
  item.scope = nav.pushScope(item.el, {
    name: "overlay:" + name,
    onPad: (button, ev) => (item.view.onPad ? item.view.onPad(button, ev) === true : false),
    onBack: () => (item.view.onBack ? item.view.onBack() : api.close()),
  });
  // Confirmations hang as a layer above the view; the view's area lies below
  if (item.view.onOpen) item.view.onOpen();
  if (!item.view.quiet && !SILENT.has(name)) sound.play("overlay-open");
}

function closeFromCore() {
  console.info("OVTRACE page closeFromCore stack=" + stack.map((i) => i.name).join(","));
  // The core closed every view (it may have dropped several at once): the topmost fades out, the ones below go at once
  const shown = top();
  for (const item of [...stack].reverse()) remove(item, item === shown);
}

export function init(el) {
  host = el;
  on("overlay.open", (p) => open(p.view, p.params || {}, p.serial === undefined ? null : p.serial));
  on("overlay.close", closeFromCore);
  // Notifications and hint cards are the toast page's (its own window)
  on("ps", (p) => {
    const item = top();
    if (!item || endingShown()) return;           // the "shutting down" panel blocks input
    // A short PS over a screen (Settings …) is the core's: it opens the Control Center in its place; closing the screen here would race it
    if (item.name === "screens" && p.kind === "short") return;
    if (item.view.onPs) item.view.onPs(p);
    else if (p.kind === "short" || p.kind === "long") {
      // PS closes whatever is open (a long PS then takes Python to Home)
      sound.play("overlay-close");
      remove(item, true);
      closedByPage(item.name, item.serial);
    }
  });
  window.__overlay = { open, get active() { return top() ? top().name : null; }, get depth() { return stack.length; } };
}
