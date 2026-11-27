// Start animation "Aurora" (E103, request 2026-10-24: "Make the start animation much nicer and
// modern."; replaces the image and sound of E92, trigger and timings stay). Runs only if the core
// appends intro=1 to the address (once per session, couch/intro.py) and the setting ui.intro is on.
// Sequence (storyboard docs/research/e103/SPEC.md 6.2): black until sound and font are ready
// (at most --t-intro-sound-wait), then image and sound together. Out of the black a seam of light pulls,
// opens as a curtain, behind it the aurora flows (components/intro-sky.js); "P", "C", "5" run
// together with a short trail and grow stronger, a shine runs across them, "LAUNCHER" pulls together from wide
// letter-spacing. Into Home at the earliest after --t-intro-hold and only once Home has its rows
// (event couch-home-ready), at the latest after --t-intro-max. Any key and PS skip
// (--t-intro-skip), the sound fades out in --t-intro-sound-fade.
// Motion happens only through a JS schedule that sets the registered values per frame (--fx-o/x/y/s,
// --in-sweep, --in-ls, --in-w): no CSS transitions, no keyframes, E52 cannot occur here.
// Test switches (only from the address and only together with intro=1): introAt=<ms> (still image, no run),
// introOut=<ms> (exit to this state), introMode=css, introScale=<0..1>.
// window.__couchIntro = {mode, scale, at, frames, …} for tests.
// E130: If "Video" is chosen (sys.state.videos), the boot video runs instead (components/intro-video.js); if
// that does not work, this animation. The suspend video counts for introActive/skipIntro too (any key skips). The
// selection of the videos (screens/boot-videos.js) registers with the router from here: intro.js always loads main.js.
import { params, role } from "../core/bridge.js";
import { h, cssMs, cssPx } from "../core/dom.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { createGuard, createSky } from "./intro-sky.js";
import { skipSuspend, startVideoIntro, suspendActive, videoFor } from "./intro-video.js";

// E130: boot-videos screen (selection from steamdeckrepo.com) only in Home; an error there costs only that screen
if (role === "home") {
  import("../screens/boot-videos.js").then((m) => router.register(...(m.screens || [])))
    .catch((e) => console.error("Bildschirm boot-videos: " + (e && e.stack || e)));
}

// Schedule in ms from the start of the image (SPEC 6.2). Times that core and tests know (hold, maximum duration,
// exit, skip, calm version) are in tokens.css.
const T = {
  seamIn: [0, 650], seamShow: [0, 250], seamOut: [850, 1300], seamGlowIn: [80, 600], seamGlowOut: [850, 1600],
  seamGlowGrow: [0, 1400], curtain: [250, 1550], skyIn: [250, 1300], zoom: [0, 3400], calmFlow: [1800, 3200],
  letters: [620, 1520], letterStep: 70, weight: [620, 1700], sweep: [1450, 2350], sub: [1500, 2400],
  halo: [900, 1700], haloSettle: [1700, 3000], hide: 1550,
  calmSky: [0, 600], calmLetters: [200, 800], calmSub: [400, 1000],
};
const ZOOM = [1.14, 1.0];             // camera pulls back (parallax of the three bands)
const ZOOM_OUT = 0.06;                // exit: the bands move forward
const PAN = 0.22;                     // sideways travel, fades out with the zoom
const FLOW0 = 11;                     // flow time of the aurora at the first frame (s)
const FLOW_CALM = 0.35;               // speed of the flow at the end (1 = at the start)
const HALO_SETTLE = 0.65;             // light behind the lettering: 0 → 1 → 0.65
const HALO_O = 0.85;
const FROM = [[-0.62, 0], [0, 0.16], [0.62, 0]];   // start of the digits in em: P from the left, C rises, 5 from the right
const TRAILS = [0.22, 0.16, 0.11, 0.07, 0.04];       // opacity of the trails, each 8 ms further back
const TRAIL_LAG = 8;
const TRAIL_SPEED = 0.06;             // from this distance per trail step (in em) full trail
const MARK_FADE = 0.7;                // exit: the lettering is gone at 70 % of the exit
const GUARD = { n: 12, slow: 28, scale: 0.5, skip: 30 };   // frame-time guard: median of 12 intervals above 28 ms, after 30 warm-up frames

let current = null;

export function introWanted() {
  return params.get("intro") === "1" && (store.state.ui || {}).intro !== false;
}

export function introActive() {
  return (!!current && !current.leaving) || suspendActive();
}

// A key press: quickly into Home (or the suspend video away, E130)
export function skipIntro() {
  if (current) current.leave(true);
  skipSuspend();
}

// ------------------------------------------------------------------ Hilfen
const clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));
const seg = (t, r) => clamp((t - r[0]) / (r[1] - r[0]));
const lerp = (a, b, k) => a + (b - a) * k;
// Curves as in tokens.css (--ease-out, --ease-in, --ease-std)
function bezier(x1, y1, x2, y2) {
  const cx = 3 * x1, bx = 3 * (x2 - x1) - cx, ax = 1 - cx - bx;
  const cy = 3 * y1, by = 3 * (y2 - y1) - cy, ay = 1 - cy - by;
  const X = (u) => ((ax * u + bx) * u + cx) * u;
  const Y = (u) => ((ay * u + by) * u + cy) * u;
  const dX = (u) => (3 * ax * u + 2 * bx) * u + cx;
  return (x) => {
    if (x <= 0) return 0;
    if (x >= 1) return 1;
    let u = x;
    for (let i = 0; i < 6; i++) { const d = dX(u); if (Math.abs(d) < 1e-6) break; u -= (X(u) - x) / d; }
    return Y(clamp(u));
  };
}
const easeOut = bezier(0.2, 0.8, 0.2, 1);
const easeIn = bezier(0.4, 0, 1, 1);
const easeStd = bezier(0.4, 0, 0.2, 1);
const expoOut = (x) => (x >= 1 ? 1 : 1 - Math.pow(2, -10 * x));
const num = (name) => parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name)) || 0;
const set = (el, name, value) => { if (el) el.style.setProperty(name, value); };

// Speed of the flow: lively at first, then calm (the image "settles"); faster during the exit
const flowSpeed = (t, o) => lerp(1, FLOW_CALM, easeStd(seg(t, T.calmFlow))) * (1 + o * 1.5);

// Test switches from the address (introWanted() already demands intro=1)
function testSwitches() {
  const number = (key) => (params.has(key) && params.get(key) !== "" && Number.isFinite(Number(params.get(key))) ? Number(params.get(key)) : null);
  return { at: number("introAt"), out: number("introOut"), css: params.get("introMode") === "css", scale: number("introScale") };
}

// homeReady: promise that is fulfilled as soon as Home has its rows
// E130: the chosen boot video; without (or with test switches for still images, or with "reduce motion") the own
export function startIntro(homeReady) {
  if (current) return current.done;
  const video = videoFor("boot");
  const test = testSwitches();
  if (video && !(store.state.ui || {}).reduceMotion && test.at === null && test.out === null) {
    const state = startVideoIntro(video, homeReady, () => {
      if (current === state) current = null;
      return startOwn(homeReady);
    });
    current = state;
    state.done.then(() => { if (current === state) current = null; });
    return state.done;
  }
  return startOwn(homeReady);
}

function startOwn(homeReady) {
  const [firstWord, ...rest] = String(document.title || "").split(" ");
  const first = (firstWord || "").toUpperCase();
  const calm = !!(store.state.ui || {}).reduceMotion;
  const test = testSwitches();
  const glyphs = [...(first || "")];

  // ---------------------------------------------------------------- Aufbau
  const sky = createSky({ wantGL: !test.css, scale: test.scale });
  const halo = h("div.intro-halo");
  const curtainTop = calm ? null : h("div.intro-curtain.is-top");
  const curtainBottom = calm ? null : h("div.intro-curtain.is-bottom");
  const seamGlow = calm ? null : h("div.intro-seam-glow");
  const seam = calm ? null : h("div.intro-seam");
  const chars = glyphs.map((c) => h("span.intro-ch", { text: c }));
  // Trails: the same digits a few milliseconds back, only while they move fast
  const trails = calm ? [] : TRAILS.map(() => glyphs.map((c) => h("span", { text: c })));
  const shine = calm ? null : h("div.intro-shine", { text: first || "" });
  const word = h("div.intro-word",
    trails.map((row) => h("div.intro-trail", row)),
    h("div.intro-glyphs", chars),
    shine);
  const sub = h("div.intro-sub", { text: rest.join(" ").toUpperCase() });
  const mark = h("div.intro-mark", word, sub);
  const el = h("div.intro", { "aria-hidden": "true", class: calm ? "is-calm" : "" },
    sky.el, halo, curtainTop, curtainBottom, seamGlow, seam, mark);
  document.body.append(el);

  const info = {
    mode: sky.mode, scale: sky.scale, at: 0, frames: 0, calm, still: test.at !== null || test.out !== null,
    gl: sky.info, guard: [], reason: sky.reason, js: { avg: 0, max: 0 }, leaving: "", soundFadeMs: 0, markO: 1, markS: 1,
    digitsO: glyphs.map(() => 0), subO: 0, shineO: 0, shineX: 0, speed: 1,
  };
  window.__couchIntro = info;

  // Read measurements once (asking getComputedStyle per frame would force a style calculation every time)
  const m = {};
  function measure() {
    m.em = cssPx("--fs-intro");
    m.feather = cssPx("--intro-feather");
    m.lsFrom = cssPx("--ls-intro-sub-from");
    m.ls = cssPx("--ls-intro-sub");
    m.subRise = cssPx("--intro-sub-rise");
    m.lift = cssPx("--intro-out-lift");
    m.outScale = num("--intro-out-scale") || 1;
    m.wFrom = num("--intro-wght-from");
    m.w = num("--intro-wght");
  }
  measure();

  // ---------------------------------------------------------------- one frame from time t (ms) and the exit o (0…1)
  function letter(i, t) {
    const k = expoOut(seg(t, [T.letters[0] + i * T.letterStep, T.letters[1] + i * T.letterStep]));
    const from = FROM[i] || [0, 0];
    return { x: from[0] * m.em * (1 - k), y: from[1] * m.em * (1 - k), k };
  }

  let flow = FLOW0;
  let curtainsGone = false;
  function frame(t, o) {
    info.at = Math.round(t);
    if (calm) return frameCalm(t, o);
    const zoom = lerp(ZOOM[0], ZOOM[1], easeOut(seg(t, T.zoom))) - ZOOM_OUT * easeIn(o);
    const pan = PAN * (1 - easeOut(seg(t, T.zoom)));
    const glow = easeOut(seg(t, T.halo)) * lerp(1, HALO_SETTLE, easeStd(seg(t, T.haloSettle)));
    if (store.visible !== false) sky.draw({ t: flow, zoom, pan, fade: easeOut(seg(t, T.skyIn)), glow });
    set(halo, "--fx-o", (HALO_O * glow * (1 - o)).toFixed(4));
    set(halo, "--fx-s", (0.8 + 0.2 * glow).toFixed(4));
    // Seam of light and curtain; afterwards gone completely (nothing left to draw)
    if (t < T.hide) {
      if (curtainsGone) { for (const e of [curtainTop, curtainBottom, seam, seamGlow]) e.hidden = false; curtainsGone = false; }
      set(seam, "--fx-s", easeOut(seg(t, T.seamIn)).toFixed(4));
      set(seam, "--fx-o", (seg(t, T.seamShow) * (1 - easeIn(seg(t, T.seamOut)))).toFixed(4));
      set(seamGlow, "--fx-o", (easeOut(seg(t, T.seamGlowIn)) * (1 - easeStd(seg(t, T.seamGlowOut)))).toFixed(4));
      set(seamGlow, "--fx-s", lerp(0.3, 1.1, easeOut(seg(t, T.seamGlowGrow))).toFixed(4));
      const open = easeStd(seg(t, T.curtain)) * (innerHeight / 2 + m.feather);
      set(curtainTop, "--fx-y", (-open).toFixed(2) + "px");
      set(curtainBottom, "--fx-y", open.toFixed(2) + "px");
    } else if (!curtainsGone) {
      for (const e of [curtainTop, curtainBottom, seam, seamGlow]) e.hidden = true;
      curtainsGone = true;
    }
    // Lettering: digits run together, trails, stroke weight
    set(word, "--in-w", lerp(m.wFrom, m.w, easeOut(seg(t, T.weight))).toFixed(1));
    chars.forEach((c, i) => {
      const now = letter(i, t);
      info.digitsO[i] = +clamp(now.k * 2.2).toFixed(4);
      set(c, "--fx-x", now.x.toFixed(2) + "px");
      set(c, "--fx-y", now.y.toFixed(2) + "px");
      set(c, "--fx-o", String(info.digitsO[i]));
      trails.forEach((row, j) => {
        const then = letter(i, t - TRAIL_LAG * (j + 1));
        const moved = Math.hypot(now.x - then.x, now.y - then.y);
        set(row[i], "--fx-x", then.x.toFixed(2) + "px");
        set(row[i], "--fx-y", then.y.toFixed(2) + "px");
        // the digit itself is already fading too: the trail never brighter than it
        set(row[i], "--fx-o", (clamp(moved / (TRAIL_SPEED * m.em)) * TRAILS[j] * clamp(now.k * 2.2)).toFixed(4));
      });
    });
    // Shine: position of the bright stripe (middle of the gradient, 300 % wide) over the lettering, 0…1 = on it
    const sweep = lerp(115, -15, easeStd(seg(t, T.sweep)));
    info.shineO = t > T.sweep[0] && t < T.sweep[1] ? 1 : 0;
    info.shineX = +(1.5 - 2 * sweep / 100).toFixed(3);
    set(shine, "--in-sweep", sweep.toFixed(2) + "%");
    set(shine, "--fx-o", String(info.shineO));
    const sb = easeOut(seg(t, T.sub));
    info.subO = +sb.toFixed(4);
    info.speed = +flowSpeed(t, o).toFixed(3);
    set(sub, "--fx-o", sb.toFixed(4));
    set(sub, "--in-ls", lerp(m.lsFrom, m.ls, expoOut(seg(t, T.sub))).toFixed(2) + "px");
    set(sub, "--fx-y", (lerp(m.subRise, 0, sb)).toFixed(2) + "px");
    exit(o);
  }

  // Exit: lettering comes closer, lifts and dissolves, the whole fades into Home
  function exit(o) {
    info.markS = 1 + (m.outScale - 1) * easeIn(o);
    info.markO = 1 - easeIn(clamp(o / MARK_FADE));
    set(mark, "--fx-s", info.markS.toFixed(4));
    set(mark, "--fx-o", info.markO.toFixed(4));
    set(mark, "--fx-y", (-m.lift * easeIn(o)).toFixed(2) + "px");
    set(el, "--fx-o", (1 - easeIn(o)).toFixed(4));
  }

  // "Reduce motion": no seam, no curtain, no zoom, no trails, no shine; the
  // aurora is a fixed image (always the same values, nothing moves) and only fades in
  function frameCalm(t, o) {
    if (store.visible !== false) sky.draw({ t: FLOW0, zoom: 1, pan: 0, fade: 1, glow: HALO_SETTLE });
    const k = easeOut(seg(t, T.calmSky));
    set(sky.el, "--fx-o", (k * (1 - o)).toFixed(4));
    set(halo, "--fx-o", (HALO_O * HALO_SETTLE * k * (1 - o)).toFixed(4));
    set(word, "--in-w", String(m.w));
    const kc = easeOut(seg(t, T.calmLetters));
    chars.forEach((c, i) => { info.digitsO[i] = +kc.toFixed(4); set(c, "--fx-o", kc.toFixed(4)); set(c, "--fx-x", "0px"); set(c, "--fx-y", "0px"); });
    info.subO = +easeOut(seg(t, T.calmSub)).toFixed(4);
    info.speed = 0;
    set(sub, "--fx-o", String(info.subO));
    set(sub, "--in-ls", m.ls.toFixed(2) + "px");
    set(sub, "--fx-y", "0px");
    info.markO = 1;
    set(el, "--fx-o", (1 - o).toFixed(4));
  }

  // Flow time up to t (still image: summed up in small steps, as it would arise during the run)
  function flowUntil(t, outMs, outDur) {
    let f = FLOW0;
    for (let x = 0; x < t; x += 4) f += flowSpeed(x, 0) * Math.min(4, t - x) / 1000;
    for (let x = 0; x < outMs; x += 4) f += flowSpeed(t, clamp(x / outDur)) * Math.min(4, outMs - x) / 1000;
    return f;
  }

  // ---------------------------------------------------------------- Ablauf
  let finish;
  const done = new Promise((resolve) => { finish = resolve; });
  const state = { leaving: false, done, leave: null };
  current = state;
  let audio = null;          // handle of the sound {stop(ms)}; muted or without output: null
  let t0 = 0;
  let running = false;
  let leaving = null;        // {start, dur}
  let ready = false;
  let timer = null;

  // first frame: all black (curtain closed, aurora dark, lettering invisible)
  frame(0, 0);

  state.leave = (quick) => {
    if (state.leaving) return;
    state.leaving = true;
    clearTimeout(timer);
    const dur = cssMs(quick ? "--t-intro-skip" : (calm ? "--t-intro-calm-out" : "--t-intro-out"));
    leaving = { start: performance.now(), dur };
    info.leaving = quick ? "skip" : "out";
    // Skip and calm version: sound out in 250 ms; otherwise the rest rings out in Home
    if (quick || calm) {
      info.soundFadeMs = cssMs("--t-intro-sound-fade");
      if (audio) audio.stop(info.soundFadeMs);
    }
    // Key already in the black lead-in: fade out softly then too
    if (!running && !info.still) {
      t0 = performance.now();
      running = true;
      requestAnimationFrame(loop);
    }
    setTimeout(() => {
      running = false;
      removeEventListener("resize", onResize);
      el.remove();
      if (current === state) current = null;
      finish();
    }, dur + 80);
  };
  let onResize = measure;

  // Still image for test photos: time fixed, no run, no sound
  if (info.still) {
    const at = Math.max(0, test.at === null ? cssMs("--t-intro-hold") : test.at);
    const outDur = cssMs("--t-intro-out");
    const outMs = test.out === null ? 0 : Math.max(0, test.out);
    const still = () => {
      measure();
      flow = flowUntil(at, outMs, outDur);
      frame(at, clamp(outMs / outDur));
      info.mode = sky.mode;
      info.scale = sky.scale;
    };
    still();
    onResize = () => { if (!state.leaving) still(); };
    addEventListener("resize", onResize);
    // The WebGL surface does not keep its image (preserveDrawingBuffer: false): redraw each frame
    const redraw = () => {
      if (state.leaving || !el.isConnected) return;
      if (store.visible !== false) sky.redraw();
      requestAnimationFrame(redraw);
    };
    requestAnimationFrame(redraw);
    return done;
  }

  addEventListener("resize", onResize);

  // At the earliest after the hold time, as soon as Home is ready; at the latest after --t-intro-max
  // (via a timer: rAF stays off when the page is not being drawn at the moment)
  const check = () => {
    if (state.leaving) return;
    const age = performance.now() - t0;
    if ((ready && age >= cssMs(calm ? "--t-intro-calm" : "--t-intro-hold")) || age >= cssMs("--t-intro-max")) state.leave(false);
    else timer = setTimeout(check, 100);
  };
  Promise.resolve(homeReady).then(() => { ready = true; }, () => { ready = true; });

  // Frame-time guard (components/intro-sky.js): too slow → smaller surface, then CSS
  const guard = createGuard(sky, GUARD);
  info.guard = guard.medians;

  let jsSum = 0;
  let lastJs = null;
  let lastTick = null;
  info.gaps = { max: 0, over25: 0 };     // intervals between frames (rAF): largest, number above 25 ms (test, report)
  function loop(ts) {
    if (!running) return;
    const js0 = performance.now();
    if (store.visible === false) guard.reset(); else guard.tick(ts);
    if (lastTick !== null) {
      const gap = ts - lastTick;
      info.gaps.max = Math.max(info.gaps.max, +gap.toFixed(2));
      if (gap > 25) info.gaps.over25 += 1;
    }
    lastTick = ts;
    const t = js0 - t0;
    const o = leaving ? clamp((js0 - leaving.start) / leaving.dur) : 0;
    // Flow time from the elapsed time (a late frame does not change the speed; at most 100 ms per step)
    flow += Math.min(100, Math.max(0, js0 - (lastJs === null ? js0 : lastJs))) / 1000 * flowSpeed(t, o);
    lastJs = js0;
    frame(t, o);
    info.frames += 1;
    info.mode = sky.mode;
    info.scale = sky.scale;
    info.reason = sky.reason;
    const js = performance.now() - js0;
    jsSum += js;
    info.js = { avg: +(jsSum / info.frames).toFixed(3), max: +Math.max(info.js.max, js).toFixed(2) };
    requestAnimationFrame(loop);
  }

  // Let image and sound begin together: wait for the decoded sound and the font, but not for long
  const wait = new Promise((resolve) => setTimeout(resolve, cssMs("--t-intro-sound-wait")));
  const fonts = document.fonts && document.fonts.load ? document.fonts.load(m.w + " " + Math.round(m.em) + "px 'Vorbis OS Intro'").catch(() => null) : null;
  Promise.race([Promise.all([sound.prepare("intro").catch(() => null), fonts]), wait]).then(() => {
    if (state.leaving) return;
    // two frames apart: the black frame stands before the animation begins
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (state.leaving) return;
      measure();
      t0 = performance.now();
      running = true;
      const got = sound.play("intro");
      audio = got && typeof got === "object" ? got : null;
      check();
      requestAnimationFrame(loop);
    }));
  });
  return done;
}
