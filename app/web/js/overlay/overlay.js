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
const stack = [];

const VIEWS = { cc: createControlCenter, screens: createScreens, osk: createOsk, web: createWeb, confirm: createConfirm, disconnected: createDisconnected, "quit-progress": createQuitProgress, saver: createSaver };
const SILENT = new Set(["disconnected", "quit-progress", "saver"]);

function top() { return stack[stack.length - 1] || null; }

function remove(item, animate) {
  if (!item) return;
  if (top() === item) nav.popScope(item.scope); else nav.dropScope(item.scope);
  const at = stack.indexOf(item);
  if (at >= 0) stack.splice(at, 1);
  document.dispatchEvent(new Event("couch-screen-change"));
  if (item.view.destroy) item.view.destroy();
  item.el.classList.add("is-leave");
  item.el.inert = true;
  if (animate) after("--t-overlay-out", () => item.el.remove()); else item.el.remove();
  const below = top();
  if (below) below.el.inert = false;
}

function closedByPage(name, serial) {
  console.info("OVTRACE page closedByPage " + name + " serial=" + serial);
  notify("overlay.closing", { ms: 180 });
  after("--t-overlay-out", () => { notify("overlay.close", { view: name, serial }); });
}

function open(name, params = {}, serial = null) {
  console.info("OVTRACE page open " + name + " serial=" + serial + " stack=" + stack.map((i) => i.name).join(","));
  const make = VIEWS[name];
  if (!make) { console.error("overlay.open: unknown view " + name); return; }
  const key = JSON.stringify(params || {});
  const known = serial === null ? null : stack.find((i) => i.serial === serial);
  if (known) {
    if (known === top() && name === "quit-progress" && known.view.set) { known.view.set(params.progress); return; }
    while (top() !== known) remove(top(), false);
    known.el.inert = false;
    if (known.key === key) return;
    remove(known, false);
  }
  const item = { name, serial, key, view: null, scope: null, el: null, id: String(params.id || "") };
  const api = {
    isActive: () => top() === item,
    close() {
      if (!stack.includes(item)) return;
      if (top() !== item) { remove(item, false); return; }
      if (!item.view.quiet) sound.play("overlay-close");
      remove(item, true);
      closedByPage(name, item.serial);
    },
  };
  const below = top();
  try {
    item.view = make(params || {}, api);
  } catch (e) {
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
  if (item.view.onOpen) item.view.onOpen();
  if (!item.view.quiet && !SILENT.has(name)) sound.play("overlay-open");
}

function closeFromCore() {
  console.info("OVTRACE page closeFromCore stack=" + stack.map((i) => i.name).join(","));
  const shown = top();
  for (const item of [...stack].reverse()) remove(item, item === shown);
}

export function init(el) {
  host = el;
  on("overlay.open", (p) => open(p.view, p.params || {}, p.serial === undefined ? null : p.serial));
  on("overlay.close", closeFromCore);
  on("ps", (p) => {
    const item = top();
    if (!item || endingShown()) return;
    if (item.name === "screens" && p.kind === "short") return;
    if (item.view.onPs) item.view.onPs(p);
    else if (p.kind === "short" || p.kind === "long") {
      sound.play("overlay-close");
      remove(item, true);
      closedByPage(item.name, item.serial);
    }
  });
  window.__overlay = { open, get active() { return top() ? top().name : null; }, get depth() { return stack.length; } };
}
