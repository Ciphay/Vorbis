// Animated background for Home and the game page (blueprint E33).
//   without game art  three large, soft light blobs slowly drifting around each other
//   with art.hero      the image in a slow drift (slight zoom and shift, 45 s there, 45 s
//                      back); on change two layers cross-fade softly, but only once the
//                      focus has rested for about 300 ms (fast scrolling loads and flickers nothing)
// Only transform is animated and opacity cross-faded, on five large layers; no
// filter, no <video>. The motion is driven by a timer with a fixed, low frame rate instead of
// a CSS animation: that way the WebView only repaints as often as this slow drift needs,
// even at 3840x2160, and it stands completely still when Home is not visible
// (store.visible, also under the screensaver), with "reduce motion", with
// ui.liveBackground = false and while the screen is covered.
//
// Custom background (E121, only with custom: Home, not the game page): Settings › Home screen
// › Background = "Custom image" or "Slideshow" (sys.state.background {mode, interval, slides, key}). Then
// this image always applies, even when a game is focused; set() only remembers the game art for later. The
// page fetches the image via gallery.backdrop: a downscaled JPEG version from the core's cache
// (at most 2560x1440, a 4K PNG cost a decode on every change), through the same layers and
// the same drift. The slideshow advances after interval seconds, counted only while the background is
// visible; it cross-fades more slowly (--t-bd-slide). Nothing is requested while Home is not visible
// or another screen lies on top. Without an image (deleted, broken, part missing) the game art applies.
//
// Pool (E129): The tile row names the images of its neighbours (±2, preloadBackdrops); they are preloaded and
// decoded (Image.decode) so the change after the rest time does not still wait for decoding. A fixed small
// pool (POOL_MAX images; a decoded 4K image costs about 33 MB), one at a time and only after the rest time
// (fast scrolling requests nothing), only while Home is on top and visible; when it is covered, the pool is
// released. Not with "reduce motion" and not with a custom background on Home (E121: there is no
// game art there). A pre-decoded image moves into the layer as the same element, and when it
// leaves the layer it returns to the pool as a neighbour. Debug helper window.__couchBackdrop (counters, wait times per change).
import { h, cssMs, decoded } from "../core/dom.js";
import { call, params } from "../core/bridge.js";
import { router } from "../core/router.js";
import { store } from "../core/store.js";

const FPS = 20;                   // enough: the drift moves by fractions of a pixel per frame
const TRIP = 90;                  // seconds for there and back
// Paths of the three light blobs: centre (in % of width/height), amplitude, orbit periods in s
const BLOBS = [
  { cls: "is-a", x: 70, y: 34, ax: 16, ay: 12, tx: 67, ty: 83, s: 0.14, ts: 59 },
  { cls: "is-b", x: 24, y: 12, ax: 14, ay: 10, tx: 79, ty: 61, s: 0.12, ts: 71 },
  { cls: "is-c", x: 46, y: 88, ax: 20, ay: 9, tx: 97, ty: 73, s: 0.16, ts: 53 },
];
const TAU = Math.PI * 2;
const OWN_MODES = ["image", "slideshow"];
const MIN_SLIDE_S = 2;            // shortest image change (the core offers from 30 s; the test stub checks with 2 s)

// ---------------------------------------------------------------- Pool of neighbour images (E129)
const POOL_MAX = 4;               // neighbours ±1 and ±2
const POOL_AFTER_MS = 150;        // after the focus changed: own image first, then the neighbours
const QUICK_MS = 60;              // an image that is not ready yet waits this long (fast scrolling asks for nothing), a ready one shows at once
const POOL_OFF = params.get("bdpool") === "0";   // test switch: without pool (before/after measurement)
const pool = new Map();           // address -> {img, ok}
const onLayer = new Set();        // addresses a Home layer is currently showing (they return on cleanup)
let poolWant = [];                // neighbours, nearest first
let poolKeep = "";                // image of the focused entry: stays until the background takes it over
let poolTimer = null;
let poolRunning = false;
const poolStats = { loaded: 0, failed: 0, hits: 0, misses: 0, returned: 0, dropped: 0, freed: 0, decodeMs: [], swaps: [] };
window.__couchBackdrop = { stats: poolStats, get pool() { return [...pool.keys()]; }, get want() { return [...poolWant]; } };

function poolAllowed() {
  const bg = store.state.background;
  const own = bg && typeof bg === "object" && OWN_MODES.includes(bg.mode);
  return !POOL_OFF && store.visible && !store.ui.reduceMotion && !own && !!router.top && router.top.id === "home";
}

function poolDrop(src) {
  if (pool.delete(src)) poolStats.dropped += 1;
}

// Neighbours of the focus tile (art.hero addresses, nearest first) and the focus tile's own image (keep)
export function preloadBackdrops(near, keep = "") {
  poolWant = [...new Set((near || []).filter((s) => typeof s === "string" && s && s !== keep))].slice(0, POOL_MAX);
  poolKeep = typeof keep === "string" ? keep : "";
  for (const src of [...pool.keys()]) if (!poolWant.includes(src) && src !== poolKeep) poolDrop(src);
  clearTimeout(poolTimer);
  poolTimer = null;
  if (poolWant.length && poolAllowed()) poolTimer = setTimeout(pump, POOL_AFTER_MS);
}

// Load and decode one at a time (never two large images at once)
async function pump() {
  poolTimer = null;
  if (poolRunning) return;
  poolRunning = true;
  try {
    for (;;) {
      if (!poolAllowed()) break;
      // What a layer still shows returns on cleanup (givePooled): do not decode it a second time
      const src = poolWant.find((s) => !pool.has(s) && !onLayer.has(s));
      if (!src) break;
      const img = h("img", { alt: "", decoding: "async" });
      img.dataset.key = src;
      img.src = src;
      const item = { img, ok: false };
      pool.set(src, item);
      const t0 = performance.now();
      item.ok = await decoded(img);
      if (item.ok) { poolStats.loaded += 1; poolStats.decodeMs.push(Math.round(performance.now() - t0)); }
      else poolStats.failed += 1;
      if (poolStats.decodeMs.length > 40) poolStats.decodeMs.shift();
      if (pool.get(src) === item && !poolWant.includes(src) && src !== poolKeep) poolDrop(src);
    }
  } finally {
    poolRunning = false;
  }
}

// Fully decoded image for the background (it leaves the pool in the process) or null
function takePooled(src) {
  const item = pool.get(src);
  if (!item || !item.ok) return null;
  pool.delete(src);
  return item.img;
}

// An image leaves its layer: if it is a neighbour, it returns to the pool without decoding again
function givePooled(img) {
  const src = img && img.dataset ? img.dataset.key : "";
  if (!src || !poolWant.includes(src) || pool.has(src) || pool.size >= POOL_MAX || !poolAllowed()) return;
  img.style.transform = "";
  pool.set(src, { img, ok: true });
  poolStats.returned += 1;
}

// Covered or invisible: release the pool (with a game in front, Home should hold no images). Same
// keys as store.visible: under the screensaver visible stays true, without saver the images would stay allocated there
store.subscribe(["visible", "ui", "background", "foreground", "saver"], () => {
  if (poolAllowed() || !pool.size) return;
  poolStats.freed += pool.size;
  pool.clear();
  clearTimeout(poolTimer);
  poolTimer = null;
});

export function createBackdrop({ custom = false } = {}) {
  const blobs = BLOBS.map((b) => h("div.bd-blob." + b.cls));
  const flow = h("div.bd-flow", blobs);
  // Three image layers: the new image always fades in on top of the standing old one, never both
  // against each other (otherwise the dark ground shows through in the middle). The third layer catches
  // a change while the previous cross-fade is still running.
  // Order in the document = stack: the new layer is inserted before the dimmer and thus lies on top.
  const layers = [0, 1, 2].map(() => ({ el: h("div.bd-layer"), vis: false, born: 0, done: null }));
  const dim = h("div.bd-dim");
  const el = h("div.backdrop", flow, layers.map((l) => l.el), dim);
  let top = null;                 // topmost layer with an image, null = none (light blobs)
  let covered = false;            // the topmost layer is fully faded in: light blobs hidden
  let key = "";                   // address of the requested image
  let shown = "";                 // address of the shown image
  let restTimer = null;
  let ticker = null;
  let clock = 0;                  // seconds of motion (stands still while nothing is painted)
  let last = 0;
  let active = true;              // false while another screen lies on top
  let entrySrc = "";              // background of the focused entry (applies without a custom background)
  // Custom background (E121): shown image (url, key), request in flight, still to be requested (dirty),
  // slideshow: due at due (performance.now), remaining time in left when covered
  const own = { url: "", key: "", pending: false, dirty: true, serial: 0, applied: "", interval: 60,
    timer: null, due: 0, left: -1 };

  function live() {
    const ui = store.state.ui || {};
    return seen() && !ui.reduceMotion && ui.liveBackground !== false;
  }

  // Visible (ignoring the motion settings): requests and the slideshow depend on this
  function seen() {
    return active && store.visible && el.isConnected && !el.closest("[hidden]");
  }

  function background() {
    const b = custom ? store.state.background : null;
    return b && typeof b === "object" ? b : {};
  }
  const ownMode = () => (OWN_MODES.includes(background().mode) ? background().mode : "");

  // One step of the motion. Computes from elapsed time, not from the number of steps:
  // a late timer does not change the speed.
  function tick() {
    const now = performance.now();
    clock += Math.min(0.25, (now - last) / 1000);
    last = now;
    paint();
  }

  function paint() {
    if (!covered) {
      // Light blobs are visible (alone or during a transition)
      BLOBS.forEach((b, i) => {
        const x = b.x + b.ax * Math.sin(TAU * clock / b.tx + i * 2.1);
        const y = b.y + b.ay * Math.cos(TAU * clock / b.ty + i * 1.3);
        const s = 1 + b.s * Math.sin(TAU * clock / b.ts + i);
        blobs[i].style.transform = "translate3d(" + x.toFixed(3) + "vw," + y.toFixed(3) + "vh,0) scale(" + s.toFixed(4) + ")";
      });
    }
    layers.forEach((layer, i) => {
      const img = layer.el.firstChild;
      if (!img || !layer.vis) return;
      // 0 → 1 → 0 over TRIP seconds, soft at the turning points
      const p = (1 - Math.cos(TAU * (clock - layer.born) / TRIP)) / 2;
      const dir = i % 2 ? -1 : 1; // neighbouring layers drift in opposite directions: the change does not look like a jump
      img.style.transform = "scale(" + (1.03 + 0.05 * p).toFixed(5) + ") translate3d(" + (dir * -1.2 * p).toFixed(4) + "%," + (-0.8 * p).toFixed(4) + "%,0)";
    });
  }

  function sync() {
    const on = live();
    el.classList.toggle("is-still", !on);
    if (on && !ticker) { last = performance.now(); ticker = setInterval(tick, 1000 / FPS); }
    else if (!on && ticker) { clearInterval(ticker); ticker = null; }
    if (custom) syncOwn();
  }

  // Duration of a layer's cross-fade (slideshow slower, E121)
  const fadeOf = (layer) => cssMs(layer.el.classList.contains("is-slow") ? "--t-bd-slide" : "--t-bd-fade");

  // Hide a layer immediately, without transition (only when it is covered or already fully transparent)
  function cut(layer) {
    clearTimeout(layer.done);
    layer.el.classList.add("is-cut");
    layer.el.classList.remove("is-on", "is-slow");
    void layer.el.offsetWidth;
    const old = layer.el.firstChild;
    layer.el.replaceChildren();
    if (old && custom) {                           // E129: neighbour back into the pool
      onLayer.delete(old.dataset.key);
      givePooled(old);
    }
    layer.el.classList.remove("is-cut");
    layer.vis = false;
  }

  function setCovered(on) {
    covered = on;
    flow.classList.toggle("is-off", on);
    if (!on) paint();
  }

  function clear() {
    top = null;
    shown = "";
    el.classList.remove("has-art");
    setCovered(false);                             // light blobs immediately underneath, the images fade out over them
    for (const layer of layers) {
      if (!layer.vis) continue;
      clearTimeout(layer.done);
      layer.el.classList.remove("is-on");
      layer.done = setTimeout(() => cut(layer), fadeOf(layer) + 50);
    }
  }

  async function swap(src, slow = false) {
    // A free layer; if all three are visible (several changes in quick succession), the bottom one
    const free = layers.find((l) => !l.vis && l !== top)
      || layers.find((l) => l.el === el.querySelector(":scope > .bd-layer"));
    // E129: pre-decoded from the pool (Home only), otherwise load now
    const t0 = performance.now();
    const pooled = custom ? takePooled(src) : null;
    const img = pooled || h("img", { alt: "", decoding: "async" });
    if (!pooled) { img.dataset.key = src; img.src = src; }
    const ok = await decoded(img);
    if (custom) {
      poolStats[pooled ? "hits" : "misses"] += 1;
      poolStats.swaps.push({ pooled: !!pooled, waitMs: Math.round(performance.now() - t0) });
      if (poolStats.swaps.length > 40) poolStats.swaps.shift();
    }
    if (key !== src) { if (pooled) givePooled(img); return; }    // another entry has been selected in the meantime
    if (!ok) { missing(src); return; }             // image missing: calm default background
    cut(free);
    if (custom) onLayer.add(src);
    el.insertBefore(free.el, dim);
    free.el.classList.toggle("is-slow", !!slow);
    free.el.replaceChildren(img);
    free.born = clock;
    free.vis = true;
    top = free;
    shown = src;
    covered = false;                               // until the new layer is fully there, do not remove anything underneath
    paint();
    void free.el.offsetWidth;
    free.el.classList.add("is-on");
    el.classList.add("has-art");
    free.done = setTimeout(() => {
      if (top !== free) return;
      // Fully faded in: nothing visible remains underneath; remove older layers and light blobs
      for (const layer of layers) if (layer !== free && layer.vis) cut(layer);
      setCovered(true);
    }, fadeOf(free) + 50);
  }

  // An image could not be loaded: with a custom background the game art applies, otherwise the light blobs
  function missing(src) {
    if (custom && src === own.url) {
      own.url = "";
      own.key = "";
      key = "";
      want(entrySrc, true);
      return;
    }
    clear();
  }

  // Request an image (empty = light blobs). instant: without any wait. An image that is already decoded (the neighbours of the focus are
  // preloaded) is shown right away, the fade (--t-bd-fade) still makes the change soft; one that is not yet waits only QUICK_MS, so
  // scrolling fast through the row does not load an image for every tile it passes
  function want(src, instant, slow = false) {
    if (src === key) return;
    key = src;
    clearTimeout(restTimer);
    const ready = !!src && custom && !!(pool.get(src) && pool.get(src).ok);
    restTimer = setTimeout(() => {
      if (key !== src || src === shown) return;
      if (src) swap(src, slow); else clear();
    }, instant || ready ? 0 : QUICK_MS);
  }

  // Shows an entry's background (art.hero) or, without an image, the light blobs.
  // instant: without the rest time (first build, an entry's own screen)
  // With a custom background (E121) the custom image stays; the game art applies as soon as it is gone.
  function set(entry, { instant = false } = {}) {
    entrySrc = (entry && entry.art && entry.art.hero) || "";
    if (custom && ownMode() && (own.url || own.pending || own.dirty)) return;
    want(entrySrc, instant);
  }

  // ---------------------------------------------------------------- custom background (E121)
  // Settings that require a new image; the interval alone only reschedules
  const signature = (b) => [b.mode || "", b.key || "", b.slides || ""].join("|");

  function onBackground() {
    const b = background();
    own.interval = Math.max(MIN_SLIDE_S, Number(b.interval) || 60);
    const sig = signature(b);
    if (sig !== own.applied) {
      own.applied = sig;
      own.dirty = true;
      own.left = -1;
    }
    syncOwn();
  }

  // On every visibility change: issue a due request, pause or resume the slideshow
  function syncOwn() {
    const mode = ownMode();
    if (!mode) {
      clearTimeout(own.timer);
      own.timer = null;
      own.serial += 1;                             // a response in flight no longer counts
      const had = own.url || own.pending;
      own.url = "";
      own.key = "";
      own.pending = false;
      own.dirty = false;
      if (had || key !== entrySrc) want(entrySrc, true);
      return;
    }
    if (!seen()) { pause(); return; }
    if (own.dirty) { fetchOwn(false); return; }
    plan();
  }

  async function fetchOwn(next) {
    clearTimeout(own.timer);
    own.timer = null;
    own.dirty = false;
    own.pending = true;
    const mine = ++own.serial;
    const mode = ownMode();
    let r = null;
    try { r = await call("gallery.backdrop", { after: next ? own.key : "" }); } catch (e) { r = null; }
    if (mine !== own.serial) return;
    own.pending = false;
    if (!ownMode()) return;
    own.url = (r && typeof r.url === "string" && r.url) || "";
    own.key = (r && r.key) || "";
    if (r && Number(r.interval) > 0) own.interval = Math.max(MIN_SLIDE_S, Number(r.interval));
    own.due = performance.now() + own.interval * 1000;
    own.left = -1;
    if (own.url) want(own.url, true, mode === "slideshow" && next);
    else want(entrySrc, true);
    plan();
  }

  // Schedule the next slideshow image (only while visible; covered time does not count)
  function plan() {
    clearTimeout(own.timer);
    own.timer = null;
    if (ownMode() !== "slideshow" || !own.url || own.pending || !seen()) return;
    if (own.left >= 0) { own.due = performance.now() + own.left; own.left = -1; }
    own.timer = setTimeout(() => { own.timer = null; if (seen()) fetchOwn(true); }, Math.max(0, own.due - performance.now()));
  }

  function pause() {
    if (own.timer) {
      clearTimeout(own.timer);
      own.timer = null;
      own.left = Math.max(0, own.due - performance.now());
    }
  }

  // foreground: with an app in front the motion stands still, even if the Control Center is open on top;
  // saver: likewise under the screensaver (store.visible, E99)
  const unsub = store.subscribe(["visible", "ui", "foreground", "saver"], sync);
  const unsubOwn = custom ? store.subscribe(["background"], onBackground) : () => {};
  if (custom) { own.applied = signature(background()); own.interval = Math.max(MIN_SLIDE_S, Number(background().interval) || 60); }
  own.dirty = custom && !!ownMode();
  paint();
  // The screen is only attached to the document after create()
  queueMicrotask(sync);
  setTimeout(sync, 0);

  return {
    el, set, sync,
    // The screen says whether it is on top (onShow/onHide): nothing moves underneath
    setActive(on) { active = !!on; sync(); },
    get moving() { return !!ticker; },
    // Debug helper (E121): what currently applies
    get own() { return { mode: ownMode(), url: own.url, key: own.key, pending: own.pending, timer: !!own.timer }; },
    destroy() {
      unsub(); unsubOwn(); clearInterval(ticker); clearTimeout(restTimer); clearTimeout(own.timer);
      ticker = null; own.serial += 1;
    },
  };
}
