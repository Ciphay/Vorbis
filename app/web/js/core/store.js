// State from Python: fetched once via sys.state, afterwards kept current via the "state" event (subsets).
// Components subscribe to individual keys.
// UI settings (state.ui, docs/RPC.md "State") take effect on the document right here:
//   reduceMotion  -> class reduce-motion on <html>
//   scale         -> data-ui-scale="1.1" | "1.2" on <html> (tokens.css then only enlarges the text)
//   themeCss      -> <style id="theme"> at the end of <head>: overrides colour tokens from tokens.css (theme, E113;
//                    the core only supplies vetted :root declarations, couch/themes.py)
//   clock24h, sounds, soundVolume, liveBackground are read by the components themselves (statusbar.js, sound.js, home.js)
import { call, on, role } from "./bridge.js";

const UI_DEFAULTS = { sounds: true, soundVolume: 60, reduceMotion: false, scale: 1, clock24h: true, liveBackground: true,
  theme: "", themeCss: "" };
const SCALES = [1, 1.1, 1.2];

const DEFAULTS = {
  role, version: "", time: 0, foreground: null, overlay: "hidden",
  running: [], pads: [], volume: { level: 0, muted: false, sink: "" },
  network: { state: "unknown", type: "", name: "" }, hdr: { supported: false, enabled: false, active: false },
  notifications: 0, jobs: [], art_job: null, update_available: false, mouseMode: false, visible: true, saver: false, starting: null, base: null,
  ui: { ...UI_DEFAULTS },
};

const state = structuredClone(DEFAULTS);
const subs = new Set();          // {keys: Set|null, fn}
let ready = false;

// Only the three steps of the setting; anything else (nonsense in settings.json) counts as 1
function scaleOf(ui) {
  const raw = Number(ui && ui.scale);
  return SCALES.find((s) => Math.abs(s - raw) < 0.01) || 1;
}

// The page is only visible when Gamescope shows one of our pages AND (in the home) no app
// is in front: sys.state.visible stays true even if only the overlay is above an app.
// Behind the game the home should draw nothing (E33). Likewise not under the screensaver
// (state.saver, E99): it is a passive view like a notification, but covers the home completely.
function seen() {
  if (state.visible === false) return false;
  if (role === "home" && state.saver === true) return false;
  return !(role === "home" && state.foreground);
}

// Theme (E113): a separate <style> after all stylesheets, same specificity as tokens.css (:root) wins this way
function applyTheme(css) {
  const text = typeof css === "string" ? css : "";
  let el = document.getElementById("theme");
  if (!text) { if (el) el.remove(); return; }
  if (!el) {
    el = document.createElement("style");
    el.id = "theme";
    document.head.appendChild(el);
  }
  if (el.textContent !== text) el.textContent = text;
}

function applyClasses() {
  const el = document.documentElement;
  // Home: not visible means an app is in front of it. Overlay: hidden.
  el.classList.toggle("is-hidden", !seen());
  // Home under an operable overlay view (Control Center, keyboard, confirmation):
  // its header steps back, otherwise it shows through blurred behind the overlay's one
  el.classList.toggle("is-overlaid", role === "home" && state.overlay === "active");
  el.classList.toggle("reduce-motion", !!(state.ui && state.ui.reduceMotion));
  const scale = scaleOf(state.ui);
  if (scale === 1) el.removeAttribute("data-ui-scale"); else el.setAttribute("data-ui-scale", String(scale));
  applyTheme(state.ui && state.ui.themeCss);
}

function merge(partial) {
  const changed = [];
  for (const [key, value] of Object.entries(partial || {})) {
    if (key === "ui" && value && typeof value === "object") state.ui = { ...UI_DEFAULTS, ...state.ui, ...value };
    else state[key] = value;
    changed.push(key);
  }
  applyClasses();
  for (const sub of [...subs]) {
    if (!sub.keys || changed.some((k) => sub.keys.has(k))) {
      try { sub.fn(state, changed); } catch (e) { console.error("store: " + (e && e.stack || e)); }
    }
  }
}

async function init() {
  on("state", merge);
  // app.changed carries the list of running apps; this keeps the state consistent even without its own
  // state event
  on("app.changed", (p) => { if (p && Array.isArray(p.running)) merge({ running: p.running }); });
  try {
    merge(await call("sys.state"));
  } catch (e) {
    console.error("sys.state: " + e.message);
    applyClasses();
  }
  ready = true;
}

// subscribe(fn) for everything or subscribe(["running", "pads"], fn) for individual keys
function subscribe(keys, fn) {
  if (typeof keys === "function") { fn = keys; keys = null; }
  const sub = { keys: keys ? new Set([].concat(keys)) : null, fn };
  subs.add(sub);
  return () => subs.delete(sub);
}

function isRunning(entryId) {
  return (state.running || []).some((r) => r.entryId === entryId);
}

// Still running, but being closed right now (grace period): do not offer “Resume” any more
// The game is gone and its cloud saves are still being uploaded
function isSyncing(entryId) {
  return (state.running || []).some((r) => r.entryId === entryId && r.syncing);
}

function isClosing(entryId) {
  return (state.running || []).some((r) => r.entryId === entryId && r.closing);
}

export const store = {
  state, init, subscribe, merge, isRunning, isClosing, isSyncing,
  get ready() { return ready; },
  get visible() { return seen(); },
  get ui() { return state.ui || UI_DEFAULTS; },
  get scale() { return scaleOf(state.ui); },
};
window.__store = store;
