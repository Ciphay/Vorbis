// Entry point of the UI. One page, two roles (URL parameter role):
//   home     screen stack: Home, Library, Settings …
//   overlay  transparent page: Control Center, on-screen keyboard, confirmations, screen host
//   toast    transparent page in a window of its own: notifications and hint cards
import { call, notify, on, role, isMock } from "./core/bridge.js";
import { h, loadIcons, cssMs } from "./core/dom.js";
import { nav } from "./core/nav.js";
import { router } from "./core/router.js";
import { sound } from "./core/sound.js";
import { store } from "./core/store.js";
import { S, fmt } from "./core/strings.js";
import { endingShown } from "./components/ending.js";
import { introActive, introWanted, skipIntro, startIntro } from "./components/intro.js";
import { registerSystemScreens } from "./screens/system.js";

const BEAT_MS = 5000;
const errors = [];              // errors of the page; the check reads them through window.__couchTest

// ------------------------------------------------------------------ Collecting and reporting errors
function report(text) {
  errors.push(text);
  if (errors.length > 50) errors.shift();
  notify("sys.log", { level: "error", text: "[" + role + "] " + text });
}
window.addEventListener("error", (e) => report((e.message || "Fehler") + " (" + (e.filename || "").split("/").pop() + ":" + e.lineno + ")"));
window.addEventListener("unhandledrejection", (e) => report("Promise: " + ((e.reason && (e.reason.stack || e.reason.message)) || e.reason)));
const consoleError = console.error.bind(console);
console.error = (...args) => { consoleError(...args); report(args.map(String).join(" ")); };

// ------------------------------------------------------------------ Rest: pause shimmer and caret
let idleTimer = null;
function touch() {
  document.documentElement.classList.remove("is-idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => document.documentElement.classList.add("is-idle"), cssMs("--t-idle"));
}

// ------------------------------------------------------------------ Input
// The last keys with area and focus before them (for test runs: where did a Cross go that "did
// nothing"?). Also read by window.__couchTest.report().
const padLog = [];
function onPadEvent(ev) {
  if (!ev || !ev.button) return;
  const cur = nav.current;
  padLog.push({ t: Math.round(performance.now()), b: ev.button, r: !!ev.repeat, scope: nav.scope ? nav.scope.name : "",
    focus: cur ? (cur.dataset.id || cur.id || cur.className).slice(0, 40) : "" });
  if (padLog.length > 30) padLog.shift();
  touch();
  // Start animation (E92): any key skips it and does not reach Home yet
  if (introActive()) { if (!ev.repeat) skipIntro(); return; }
  nav.handlePad(ev.button, { repeat: !!ev.repeat });
}

// Keyboard for trying things in mock mode (in real operation keys only come from the pad)
const KEYS = {
  ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
  Enter: "cross", " ": "cross", Escape: "circle", Backspace: "circle", o: "options", x: "square", y: "triangle",
  q: "l1", e: "r1", 1: "l2", 3: "r2", t: "touchpad", c: "create", f: "l3", g: "r3",
};
// The keyboard drives the pages like a pad. In the browser (mock) the key goes straight to the page; in the console it goes to Python as
// a pad key (input.inject), so that it is routed and handled like one: Home, overlay, long and short PS. p = PS, h = long PS, Home = PS.
function sendKey(button, repeat) {
  if (isMock) window.__couch.dispatch(button === "ps" ? "ps" : button === "ps-long" ? "ps" : "pad",
    button === "ps" ? { kind: "short" } : button === "ps-long" ? { kind: "long" } : { button, repeat });
  else notify("input.inject", { button });
}
function bindKeyboard() {
  window.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (e.target && e.target.closest && e.target.closest("input, textarea, select, [contenteditable='true']")) return;
    if (e.key === "p" || e.key === "Home") { e.preventDefault(); sendKey("ps", false); return; }
    if (e.key === "h") { e.preventDefault(); sendKey("ps-long", false); return; }
    const button = e.key === "Tab" ? (e.shiftKey ? "up" : "down") : KEYS[e.key];
    if (!button) return;
    e.preventDefault();
    sendKey(button, e.repeat);
  });
}

// ------------------------------------------------------------------ first frame and heartbeat
function lifeSigns() {
  // Double rAF: the first call is before drawing, the second after the first frame
  requestAnimationFrame(() => requestAnimationFrame(() => notify("sys.firstFrame", { role })));
  // The heartbeat comes from the page: if it draws, from the frame clock; otherwise from the timer
  setInterval(() => {
    let sent = false;
    const send = () => { if (!sent) { sent = true; notify("sys.beat", { role }); } };
    if (store.visible) requestAnimationFrame(send);
    setTimeout(send, 1000);
  }, BEAT_MS);
}

// ------------------------------------------------------------------ Rolle home
async function startHome() {
  const [home, library, hub, loading, gameSettings, settings, dialogs, toasts] = await Promise.all([
    import("./screens/home.js"), import("./screens/library.js"), import("./screens/hub.js"), import("./screens/loading.js"),
    import("./screens/game-settings.js"), import("./screens/settings.js"), import("./components/dialog.js"), import("./components/toast.js"),
  ]);
  const app = h("div#app");
  document.body.append(app, h("div#layers"));
  router.init(app);
  router.register(home.default, library.default, hub.default, loading.default, gameSettings.default, settings.settingsRoot, settings.settingsPage);
  await registerSystemScreens(router, report);
  // The store belongs to the Home only
  try {
    const [store, storeItem] = await Promise.all([import("./screens/store.js"), import("./screens/store-item.js")]);
    router.register(store.default, storeItem.default);
  } catch (e) {
    report("Bildschirme des Stores: " + (e && e.stack || e));
  }
  router.go("home");
  // E105: setup assistant on first start (sys.state.setup.due); the start animation lies
  // on top, the assistant is visible as soon as it fades out
  // The system installer (ISO live session): its screens instead of the Home flows
  const installer = !!(store.state.osinstall && store.state.osinstall.active && router.known("osi-language"));
  if (installer) {
    // Also operated with the mouse (nothing is paired yet): the pointer shows, unlike in the console
    document.documentElement.classList.add("is-installer");
    router.replace("osi-controller", {});
  }
  else if (store.state.setup && store.state.setup.due && router.known("setup-welcome")) router.go("setup-welcome", { auto: true });

  // Start of an app: loading screen and error dialog (screens/loading.js)
  const launch = loading.setupLaunchFlow();
  // Long PS always leads back to Home: close all screens above it
  // (not while the "shutting down" panel stands: it blocks input)
  on("ps", (p) => { if (p && p.kind === "long") { if (!launch.active && !endingShown()) router.backTo("home"); } });
  // "Home" in the Control Center: also leaves Settings, Library ... (not while a loading screen stands)
  on("ui.home", () => { if (!launch.active) router.backTo("home"); });
  window.__toast = toasts.toast;
}

// ------------------------------------------------------------------ Rolle overlay
async function startOverlay() {
  const overlay = await import("./overlay/overlay.js");
  const host = h("div#overlay");
  document.body.append(host, h("div#layers"));
  overlay.init(host);
  // Gamescope draws only one overlay window at a time, so while the Control Center (or any overlay view) is on screen the toast window is
  // hidden and the notifications are drawn here, in the page that is visible. No sound here: the toast page plays it.
  const [{ toast }, { showHint }] = await Promise.all([import("./components/toast.js"), import("./overlay/notices.js")]);
  on("toast", (p) => toast({ id: p.id, title: p.title, body: p.body, icon: p.icon, sound: false, seconds: p.seconds }));
  on("hint", (p) => { showHint(p, host); });
}

// ------------------------------------------------------------------ Rolle toast
// Notifications and hint cards: a window of its own above the overlay, never with input (display time and rules come with the events)
async function startToast() {
  const [{ toast }, { showHint }] = await Promise.all([import("./components/toast.js"), import("./overlay/notices.js")]);
  const host = h("div#overlay");
  document.body.append(host, h("div#layers"));
  on("toast", (p) => toast({ id: p.id, title: p.title, body: p.body, icon: p.icon, sound: p.sound, seconds: p.seconds }));
  on("hint", (p) => { showHint(p, host); });
}

// ------------------------------------------------------------------ Test helpers (tools/web-shot)
function round(n) { return Math.round(n * 100) / 100; }
window.__couchTest = {
  errors,
  extra: null,                 // free field: test steps store results here (js: step in tools/web-shot)
  focusCount: () => document.querySelectorAll(".is-focus").length,
  // Angle of the ring shimmer: if it changes between two queries, the animation runs
  ringAngle() {
    const el = document.querySelector(".is-focus");
    return el ? getComputedStyle(el, "::after").getPropertyValue("--ring-angle") : null;
  },
  // State in one piece, as JSON text (evaluate_javascript does not deliver objects with promises)
  report(selectors = []) {
    const focus = [...document.querySelectorAll(".is-focus")];
    const rect = (el) => { const r = el.getBoundingClientRect(); return [round(r.left), round(r.top), round(r.width), round(r.height)]; };
    const rects = {};
    for (const sel of selectors) rects[sel] = [...document.querySelectorAll(sel)].slice(0, 60).map(rect);
    return JSON.stringify({
      role, mock: isMock, w: innerWidth, h: innerHeight, rem: parseFloat(getComputedStyle(document.documentElement).fontSize),
      screens: router.ids, scopes: nav.depth, focusCount: focus.length,
      focus: focus[0] ? { cls: focus[0].className, id: focus[0].id || focus[0].dataset.id || focus[0].dataset.rowId || "", text: (focus[0].textContent || "").trim().slice(0, 60), rect: rect(focus[0]) } : null,
      errors: [...errors], overflow: this.overflow(), rects,
      calls: window.__mock ? window.__mock.calls.map((c) => c.method) : [],
      sounds: [...sound.played],
      pads: padLog.slice(-12),
      classes: document.documentElement.className,
      extra: this.extra,
    });
  },
  // Texts that run past their box without being truncated (should be empty)
  overflow() {
    const out = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
    for (let el = walker.nextNode(); el; el = walker.nextNode()) {
      if (el.closest("[hidden], [inert], #sprite, #dev-backdrop") || !el.childNodes.length) continue;
      if (![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
      const style = getComputedStyle(el);
      if (style.visibility === "hidden" || Number(style.opacity) === 0) continue;
      // Text in a truncating parent box (marquee of the selection list, also while it runs):
      // the box is what is visible
      const host = el.parentElement && (getComputedStyle(el.parentElement).textOverflow === "ellipsis" || el.classList.contains("mq")) ? el.parentElement : null;
      const r = (host || el).getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const clipped = !!host || style.textOverflow === "ellipsis" || style.webkitLineClamp !== "none" || style.overflow === "hidden";
      // The focus ring (::after with negative inset, base.css) counts in scrollWidth: its overhang on the right
      // is no overflow (otherwise a false alarm for the focused tab .tab, which carries its own text)
      let ring = 0;
      if (el.matches(".is-focus, .is-held")) ring = Math.max(0, -parseFloat(getComputedStyle(el, "::after").right) || 0);
      const tooWide = el.scrollWidth > el.clientWidth + 1 + ring && !clipped;
      const bounds = el.closest("[data-bounds]");
      let outside = false;
      if (bounds) {
        const b = bounds.getBoundingClientRect();
        // A panel that scrolls vertically (long menus, E74): scrolled-away entries lie outside on purpose
        const rolls = bounds.scrollHeight > bounds.clientHeight + 1 && getComputedStyle(bounds).overflowY !== "visible";
        outside = r.left < b.left - 1 || r.right > b.right + 1 || (!rolls && (r.top < b.top - 1 || r.bottom > b.bottom + 1));
      }
      const offscreen = r.right > innerWidth + 1 && r.left < innerWidth && !el.closest(".tile-row, .lib-view, .cc-cards");
      if (tooWide || outside || offscreen) out.push({ text: el.textContent.trim().slice(0, 40), cls: el.className, why: tooWide ? "breiter als Kasten" : outside ? "ragt aus der Tafel" : "ragt aus dem Bild" });
    }
    return out;
  },
  soundTest: (pack = "") => sound.selfTest(pack).then((r) => JSON.stringify(r)),
};

// ------------------------------------------------------------------ Start
async function boot() {
  document.body.dataset.role = role;
  await loadIcons();
  nav.init();
  await store.init();
  on("pad", onPadEvent);
  on("ps", () => { touch(); if (introActive()) skipIntro(); });
  // Keyboard and mouse drive the Home and the overlay like a pad (the toast page takes no input)
  if (role !== "toast") { bindKeyboard(); (await import("./core/pointer.js")).enablePointer(); }
  if (role === "home" && introWanted()) {
    // before Home is built: the first frame is already the start animation
    startIntro(new Promise((resolve) => document.addEventListener("couch-home-ready", resolve, { once: true })));
  }
  if (role === "overlay") await startOverlay(); else if (role === "toast") await startToast(); else await startHome();
  touch();
  sound.preload();
  lifeSigns();
  window.__couchReady = true;
}

boot().catch((e) => report("Start: " + (e && e.stack || e)));
