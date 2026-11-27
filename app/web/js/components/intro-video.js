// Boot video and sleep-mode video from steamdeckrepo.com (E130). The core puts the chosen video into the data folder
// and lists it in sys.state.videos {style, boot, suspend, suspendOn} (wiring_videos.py); the page plays it from there.
//   Boot video     instead of the own boot animation (components/intro.js), when ui.intro is on and "Video" is chosen:
//                  black until the video is ready to play (at most WAIT_MS), then with sound at the volume of the
//                  UI sounds; into the Home after the end, at the earliest when the Home has its rows, at the latest after
//                  BOOT_MAX_MS. Any key and PS skip. If anything goes wrong (file missing, error, no picture
//                  within WAIT_MS, playback refused), the own animation runs. "Reduce motion": the own,
//                  calm version (a video is motion).
//   Sleep mode     event video.suspend {url, maxMs} to the page that chose sleep mode (power.py): the video
//                  for at most maxMs, then video.played; afterwards the screen stays black until the machine wakes up (the
//                  wall clock jumps relative to performance.now), a key arrives or COVER_MS have passed.
// Fade in and out via a JS schedule on --fx-o (no CSS transitions, like intro.js, E52). With ?mute=1
// (test runs) the video is silent. Test helper window.__couchVideo.
// The whole file is played as a Blob (fetch via couch://art), not the address itself: that is how WebKitGTK 2.54
// also played the trailers here (E123), and it does not depend on whether the source supports partial requests (Range).
import { call, on, params } from "../core/bridge.js";
import { h, cssMs } from "../core/dom.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";

const WAIT_MS = 2500;             // how long the boot video may take until the first picture
const BOOT_MAX_MS = 31000;        // longest boot video (the selection offers up to 30 s)
const COVER_MS = 8000;            // sleep mode: how long it stays black after the video if nothing happens
const WAKE_JUMP_MS = 3000;        // wall clock ahead of performance.now by more than this: the machine has slept
const FADE_IN_MS = 250;
const RETRY_MS = 300;             // second attempt if play() refuses

const info = { state: "idle", kind: "", reason: "", played: 0, skipped: false, volume: 0, muted: false, w: 0, h: 0 };
window.__couchVideo = info;

const clamp = (x) => Math.max(0, Math.min(1, x));

function volume() {
  const ui = store.ui || {};
  const raw = Number(ui.soundVolume ?? 60);
  if (ui.sounds === false) return 0;
  return clamp((Number.isFinite(raw) ? raw : 60) / 100);
}

// Chosen video of a kind from sys.state.videos, otherwise null. The boot video only if it is the boot animation.
export function videoFor(kind) {
  const v = store.state.videos;
  if (!v || typeof v !== "object") return null;
  const item = v[kind];
  if (!item || typeof item.url !== "string" || !item.url) return null;
  if (kind === "boot" && v.style !== "video") return null;
  if (kind === "suspend" && v.suspendOn !== true) return null;
  return item;
}

// The file as a Blob URL (null if it is missing or not readable)
async function blobOf(url) {
  try {
    const r = await fetch(url);
    if (!r.ok) return null;
    const b = await r.blob();
    return b.size ? URL.createObjectURL(new Blob([b], { type: "video/webm" })) : null;
  } catch (e) {
    return null;
  }
}

// An element with video above everything; opacity via schedule. ready: Promise, fulfilled with true as soon as the source is set
function stage(url, cls) {
  const video = h("video", { playsinline: true, preload: "auto", disablepictureinpicture: true });
  const muted = sound.muted || params.get("mute") === "1" || volume() <= 0;
  video.muted = muted;
  video.volume = muted ? 0 : volume();
  info.muted = muted;
  info.volume = +video.volume.toFixed(3);
  const el = h("div.intro-video" + (cls ? "." + cls : ""), { "aria-hidden": "true" }, video);
  el.style.setProperty("--fx-o", "1");
  document.body.append(el);
  const ready = blobOf(url).then((src) => {
    if (!src || !el.isConnected) { if (src) URL.revokeObjectURL(src); return false; }
    video.dataset.blob = src;
    video.src = src;
    return true;
  });
  return { el, video, ready };
}

// Opacity from from to to in ms (set per frame), then then()
function fade(el, from, to, ms, then, media) {
  const t0 = performance.now();
  const v0 = media ? media.volume : 0;
  const step = () => {
    const k = clamp((performance.now() - t0) / Math.max(1, ms));
    el.style.setProperty("--fx-o", (from + (to - from) * k).toFixed(4));
    if (media && !media.muted) media.volume = clamp(v0 * (to < from ? 1 - k : 1));
    if (k < 1 && el.isConnected) requestAnimationFrame(step);
    else if (then) then();
  };
  // rAF stays off when the page is not currently being painted: then jump straight to the end
  if (store.visible === false) { el.style.setProperty("--fx-o", String(to)); if (then) then(); return; }
  requestAnimationFrame(step);
}

function release(video) {
  try { video.pause(); } catch (e) { /* already gone */ }
  video.removeAttribute("src");
  video.load();
  if (video.dataset.blob) { URL.revokeObjectURL(video.dataset.blob); delete video.dataset.blob; }
}

// ------------------------------------------------------------------ Boot video
// homeReady: Promise as for the own animation; fallback(): starts the own animation and returns its done.
// Returns the state {done, leaving, leave(quick)} for intro.js (introActive, skipIntro).
export function startVideoIntro(item, homeReady, fallback) {
  const { el, video, ready: loaded } = stage(item.url, "is-boot");
  el.style.setProperty("--fx-o", "1");
  let finish;
  const done = new Promise((resolve) => { finish = resolve; });
  const state = { leaving: false, done, leave: null, video: true };
  let ready = false;
  let started = false;
  let ended = false;
  let t0 = performance.now();
  let waitTimer = null;
  let maxTimer = null;
  Object.assign(info, { state: "loading", kind: "boot", reason: "", played: 0, skipped: false });
  Promise.resolve(homeReady).then(() => { ready = true; tryLeave(); }, () => { ready = true; tryLeave(); });

  function cleanup() {
    clearTimeout(waitTimer);
    clearTimeout(maxTimer);
    release(video);
    el.remove();
  }

  // No picture so far: the own animation (it starts black, the switch is not visible)
  function fail(reason) {
    if (state.leaving || started) return;
    state.leaving = true;
    info.state = "fallback";
    info.reason = reason;
    cleanup();
    Promise.resolve(fallback()).then(finish, finish);
  }

  function tryLeave() {
    if (!state.leaving && ended && ready) state.leave(false);
  }

  state.leave = (quick) => {
    if (state.leaving) return;
    state.leaving = true;
    info.skipped = !!quick;
    info.state = quick ? "skipped" : "out";
    info.played = Math.round(performance.now() - t0);
    clearTimeout(waitTimer);
    clearTimeout(maxTimer);
    fade(el, Number(el.style.getPropertyValue("--fx-o")) || 1, 0, cssMs(quick ? "--t-intro-skip" : "--t-intro-out"), () => {
      cleanup();
      finish();
    }, video);
  };

  // Error before the first picture: the own animation; in the middle of the video: into the Home
  video.addEventListener("error", () => { if (started) state.leave(false); else fail("error"); });
  video.addEventListener("playing", () => {
    if (state.leaving || started) return;
    started = true;
    clearTimeout(waitTimer);
    t0 = performance.now();
    info.state = "playing";
    info.w = video.videoWidth;
    info.h = video.videoHeight;
    maxTimer = setTimeout(() => { ended = true; tryLeave(); if (!ready) maxTimer = setTimeout(() => state.leave(false), cssMs("--t-intro-max")); }, BOOT_MAX_MS);
  });
  // End: the last frame stays until the Home is ready (at the latest --t-intro-max later)
  video.addEventListener("ended", () => {
    ended = true;
    info.state = "ended";
    info.played = Math.round(performance.now() - t0);
    if (!ready) { clearTimeout(maxTimer); maxTimer = setTimeout(() => state.leave(false), cssMs("--t-intro-max")); }
    tryLeave();
  });
  waitTimer = setTimeout(() => fail("timeout"), WAIT_MS);
  loaded.then((ok) => {
    if (state.leaving) return;
    if (!ok) { fail("missing"); return; }
    // Try once more: in the invisible Gamescope the first play() was refused once after the web process started,
    // the same file played afterwards (2026-10-27); a second no means the own animation
    video.play().catch(() => setTimeout(() => {
      if (!state.leaving && !started) video.play().catch((e) => fail("refused:" + ((e && e.name) || "")));
    }, RETRY_MS));
  });
  return state;
}

// ------------------------------------------------------------------ Sleep mode video
let sleeping = null;              // {el, video, leave(quick)}

export function suspendActive() {
  return !!sleeping && !sleeping.gone;
}

// A key: video or black picture gone (after waking up this is the first press)
export function skipSuspend() {
  if (sleeping) sleeping.leave(true);
}

function playSuspend(p) {
  const url = p && typeof p.url === "string" ? p.url : "";
  const maxMs = Math.max(500, Math.min(10000, Number(p && p.maxMs) || 5000));
  if (sleeping) sleeping.leave(true);
  if (!url) { call("video.played", {}).catch(() => {}); return; }
  const { el, video, ready: loaded } = stage(url, "is-suspend");
  el.style.setProperty("--fx-o", "0");
  Object.assign(info, { state: "loading", kind: "suspend", reason: "", played: 0, skipped: false });
  const me = { el, video, gone: false, leave: null };
  sleeping = me;
  let reported = false;
  let t0 = performance.now();
  let wall = Date.now();
  let mono = performance.now();
  let stopTimer = null;
  let coverTimer = null;
  let wakeTimer = null;

  // Video finished (or did not work): report to the core, it then sleeps; the screen stays black
  function report(reason) {
    if (reported) return;
    reported = true;
    clearTimeout(stopTimer);
    info.reason = reason || info.reason;
    info.played = Math.round(performance.now() - t0);
    try { video.pause(); } catch (e) { /* already off */ }
    video.style.visibility = "hidden";
    call("video.played", {}).catch(() => {});
    wall = Date.now();
    mono = performance.now();
    coverTimer = setTimeout(() => me.leave(false), COVER_MS);
    wakeTimer = setInterval(() => {
      const awake = (Date.now() - wall) - (performance.now() - mono) > WAKE_JUMP_MS;
      if (awake) me.leave(false);
    }, 250);
  }

  me.leave = (quick) => {
    if (me.gone) return;
    me.gone = true;
    if (!reported) { info.skipped = !!quick; report(quick ? "skipped" : "left"); }
    clearTimeout(coverTimer);
    clearInterval(wakeTimer);
    info.state = "idle";
    fade(el, Number(el.style.getPropertyValue("--fx-o")) || 1, 0, cssMs("--t-intro-skip"), () => {
      release(video);
      el.remove();
      if (sleeping === me) sleeping = null;
    });
  };

  video.addEventListener("error", () => { info.state = "failed"; report("error"); });
  video.addEventListener("ended", () => { info.state = "ended"; report("ended"); });
  video.addEventListener("playing", () => {
    if (reported) return;
    t0 = performance.now();
    info.state = "playing";
    info.w = video.videoWidth;
    info.h = video.videoHeight;
    fade(el, 0, 1, FADE_IN_MS);
    clearTimeout(stopTimer);
    stopTimer = setTimeout(() => report("max"), maxMs);
  });
  // If no picture comes at all, the machine sleeps anyway (the core does not wait any longer in any case)
  stopTimer = setTimeout(() => report("timeout"), maxMs);
  loaded.then((ok) => {
    if (reported) return;
    if (!ok) { info.state = "failed"; report("missing"); return; }
    video.play().catch((e) => report("refused:" + ((e && e.name) || "")));
  });
}

on("video.suspend", playSuspend);
