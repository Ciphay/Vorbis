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
const errors = [];

function report(text) {
  errors.push(text);
  if (errors.length > 50) errors.shift();
  notify("sys.log", { level: "error", text: "[" + role + "] " + text });
}
window.addEventListener("error", (e) => report((e.message || "Fehler") + " (" + (e.filename || "").split("/").pop() + ":" + e.lineno + ")"));
window.addEventListener("unhandledrejection", (e) => report("Promise: " + ((e.reason && (e.reason.stack || e.reason.message)) || e.reason)));
const consoleError = console.error.bind(console);
console.error = (...args) => { consoleError(...args); report(args.map(String).join(" ")); };

let idleTimer = null;
function touch() {
  document.documentElement.classList.remove("is-idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => document.documentElement.classList.add("is-idle"), cssMs("--t-idle"));
}

const padLog = [];
function onPadEvent(ev) {
  if (!ev || !ev.button) return;
  const cur = nav.current;
  padLog.push({ t: Math.round(performance.now()), b: ev.button, r: !!ev.repeat, scope: nav.scope ? nav.scope.name : "",
    focus: cur ? (cur.dataset.id || cur.id || cur.className).slice(0, 40) : "" });
  if (padLog.length > 30) padLog.shift();
  touch();
  if (introActive()) { if (!ev.repeat) skipIntro(); return; }
  nav.handlePad(ev.button, { repeat: !!ev.repeat });
}

const KEYS = {
  ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
  Enter: "cross", " ": "cross", Escape: "circle", Backspace: "circle", o: "options", x: "square", y: "triangle",
  q: "l1", e: "r1", 1: "l2", 3: "r2", t: "touchpad", c: "create", f: "l3", g: "r3",
};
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

function lifeSigns() {
  requestAnimationFrame(() => requestAnimationFrame(() => notify("sys.firstFrame", { role })));
  setInterval(() => {
    let sent = false;
    const send = () => { if (!sent) { sent = true; notify("sys.beat", { role }); } };
    if (store.visible) requestAnimationFrame(send);
    setTimeout(send, 1000);
  }, BEAT_MS);
}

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
  try {
    const [store, storeItem] = await Promise.all([import("./screens/store.js"), import("./screens/store-item.js")]);
    router.register(store.default, storeItem.default);
  } catch (e) {
    report("Bildschirme des Stores: " + (e && e.stack || e));
  }
  router.go("home");
  const installer = !!(store.state.osinstall && store.state.osinstall.active && router.known("osi-language"));
  if (installer) {
    document.documentElement.classList.add("is-installer");
    router.replace("osi-controller", {});
  }
  else if (store.state.setup && store.state.setup.due && router.known("setup-welcome")) router.go("setup-welcome", { auto: true });

  const launch = loading.setupLaunchFlow();
  on("ps", (p) => { if (p && p.kind === "long") { if (!launch.active && !endingShown()) router.backTo("home"); } });
  on("ui.home", () => { if (!launch.active) router.backTo("home"); });
  window.__toast = toasts.toast;
}

async function startOverlay() {
  const overlay = await import("./overlay/overlay.js");
  const host = h("div#overlay");
  document.body.append(host, h("div#layers"));
  overlay.init(host);
}

async function startToast() {
  const [{ toast }, { showHint }] = await Promise.all([import("./components/toast.js"), import("./overlay/notices.js")]);
  const host = h("div#overlay");
  document.body.append(host, h("div#layers"));
  on("toast", (p) => toast({ id: p.id, title: p.title, body: p.body, icon: p.icon, sound: p.sound, seconds: p.seconds }));
  on("hint", (p) => { showHint(p, host); });
}

function round(n) { return Math.round(n * 100) / 100; }
window.__couchTest = {
  errors,
  extra: null,
  focusCount: () => document.querySelectorAll(".is-focus").length,
  ringAngle() {
    const el = document.querySelector(".is-focus");
    return el ? getComputedStyle(el, "::after").getPropertyValue("--ring-angle") : null;
  },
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
  overflow() {
    const out = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
    for (let el = walker.nextNode(); el; el = walker.nextNode()) {
      if (el.closest("[hidden], [inert], #sprite, #dev-backdrop") || !el.childNodes.length) continue;
      if (![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
      const style = getComputedStyle(el);
      if (style.visibility === "hidden" || Number(style.opacity) === 0) continue;
      const host = el.parentElement && (getComputedStyle(el.parentElement).textOverflow === "ellipsis" || el.classList.contains("mq")) ? el.parentElement : null;
      const r = (host || el).getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const clipped = !!host || style.textOverflow === "ellipsis" || style.webkitLineClamp !== "none" || style.overflow === "hidden";
      let ring = 0;
      if (el.matches(".is-focus, .is-held")) ring = Math.max(0, -parseFloat(getComputedStyle(el, "::after").right) || 0);
      const tooWide = el.scrollWidth > el.clientWidth + 1 + ring && !clipped;
      const bounds = el.closest("[data-bounds]");
      let outside = false;
      if (bounds) {
        const b = bounds.getBoundingClientRect();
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

async function boot() {
  document.body.dataset.role = role;
  await loadIcons();
  nav.init();
  await store.init();
  on("pad", onPadEvent);
  on("ps", () => { touch(); if (introActive()) skipIntro(); });
  if (role !== "toast") { bindKeyboard(); (await import("./core/pointer.js")).enablePointer(); }
  if (role === "home" && introWanted()) {
    startIntro(new Promise((resolve) => document.addEventListener("couch-home-ready", resolve, { once: true })));
  }
  if (role === "overlay") await startOverlay(); else if (role === "toast") await startToast(); else await startHome();
  touch();
  sound.preload();
  lifeSigns();
  window.__couchReady = true;
}

boot().catch((e) => report("Start: " + (e && e.stack || e)));
