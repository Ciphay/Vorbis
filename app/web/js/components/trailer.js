// Trailer and game music behind the hub (E123, E132). If the selection rests REST_MS on a game (home hub or
// game page), the page asks game.trailer and plays the address the core names: a data stream of the
// trailer service on 127.0.0.1 (trailerfeed.py). The core fetches the pieces itself and passes them on as one file;
// the page loads nothing into memory (no blob any more, E132).
//   Video (setting "Trailer in the background", sys.state.trailers): up to 720p, muted, in a layer of its own directly
//         above the background and below row and hub; fades in softly. backdrop.js stays without <video> (E33).
//   Sound (setting "Game music in Home", sys.state.game_music, default off): quiet (volume of the UI sounds times
//         MUSIC_LEVEL), faded in and out softly. With video the layer plays the version with sound (av: picture and sound in
//         one file, no sync needed), without video only the sound (audio). Never while a game or an app is running
//         (except paused games, which are silent), so never over a game or a media app.
// Back to the picture or silence: end, another entry, leaving the screen or covered (also the game start: the
// loading screen lies above), page not visible (store.visible), switch off. The picture additionally with "Reduce
// motion", "Animated background" off and in Home with its own background (sys.state.background, E121).
// Discarded (still image, not restarted for this entry): no first frame after START_MS, time stands still while playing
// STALL_MS, error of the element, stream longer than its length plus OVER_S. If the web process hangs anyway, the
// core leaves out the trailer of this game next time (wiring_gameinfo.page_reset).
// With ?mute=1 (check runs) no audible element is ever created: the music then only counts its state ("silent").
import { h, cssMs } from "../core/dom.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { gameTrailer, wantsInfo } from "./gameinfo.js";

const REST_MS = 3000;             // the selection rests this long before loading
const START_MS = 10000;           // this long may pass until the first frame or sound
const STALL_MS = 8000;            // if time stands still while playing this long, the trailer is discarded
const OVER_S = 20;                // a trailer may run this much longer than its length
const RETRY_MS = 300;             // a rejected play() right after the web process starts (E130): once more
const OWN_MODES = ["image", "slideshow"];
const MUSIC_LEVEL = 0.4;          // "quiet": share of the UI sounds' volume
const MUSIC_IN_MS = 1500;
const MUSIC_TAIL_S = 1.5;         // the sound fades out this long before the end

// hubEl: the hub; the layer hangs itself into the same screen, directly behind its .backdrop.
// opts (store, E132): source(entry) instead of the entry's game.trailer, attach(el) instead of behind .backdrop, music: false
export function createTrailer(hubEl, opts = {}) {
  const video = h("video", { muted: true, playsinline: true, preload: "auto", disablepictureinpicture: true });
  video.muted = true;
  const audio = h("audio", { preload: "auto" });
  const el = h("div.trailer", { "aria-hidden": "true" }, video, h("div.trailer-dim"));
  const withMusic = opts.music !== false;
  let entry = null;
  let restTimer = null;
  let fadeTimer = null;
  let rampTimer = null;
  let guard = null;
  let serial = 0;
  let media = null;               // the element that is playing right now (video or audio)
  let mode = "";                  // "video" (muted), "av" (picture with sound), "audio" (sound only), "silent" (check run)
  let info = null;                // reply of game.trailer for the running trailer
  let playing = false;            // picture is running (faded in)
  let music = false;              // sound is running (also "silent" in a check run)
  let tail = false;               // the sound fades out towards the end
  let began = 0;                  // start of loading or last progress (watchdog)
  let lastTime = -1;
  let done = "";                  // it is over for this entry (end, no trailer, error): not restarted
  // Check helper (window.__couchTest): what the layer is doing right now
  const stats = { state: "idle", music: "idle", id: "", mode: "", error: "" };
  function setState(state, error) {
    stats.state = state;
    el.dataset.state = state;
    if (error !== undefined) { stats.error = error; el.dataset.error = error; }
  }
  function setMusic(state) {
    stats.music = state;
    el.dataset.music = state;
  }

  function screenEl() { return hubEl.closest(".screen"); }

  function attach() {
    if (el.isConnected) return true;
    if (opts.attach) return opts.attach(el) !== false && el.isConnected;
    const root = hubEl.parentElement;
    if (!root) return false;
    const bd = root.querySelector(":scope > .backdrop");
    if (bd) bd.after(el); else root.prepend(el);
    return true;
  }

  // Is its own screen on top (no other above it, not covered) and is the page visible?
  function common() {
    const scr = screenEl();
    const top = router.top;
    return !!(store.visible && scr && top && top.inst.el === scr && !scr.inert && !scr.hidden && wantsInfo(entry));
  }

  function videoAllowed() {
    const ui = store.ui;
    if (store.state.trailers === false || ui.reduceMotion || ui.liveBackground === false) return false;
    const scr = screenEl();
    const bg = store.state.background;
    // Own background in Home (E121): there is no game image at all then, so no trailer either
    if (scr && scr.dataset.screen === "home" && bg && OWN_MODES.includes(bg.mode)) return false;
    return common();
  }

  // Volume of the UI sounds (audio.ui_volume as ui.soundVolume 0..100), quieter
  function level() {
    const raw = Number(store.ui.soundVolume ?? 60);
    return Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 60)) / 100 * MUSIC_LEVEL;
  }

  function musicAllowed() {
    if (!withMusic || store.state.game_music !== true || level() <= 0) return false;
    // If a game or an app is running (also in the background), the music is silent; paused games are quiet
    // (kinds like launch/spec.APP_KINDS: game and emulator are games, media, browser, desktop, tool are apps)
    const busy = (store.state.running || []).some((r) => !["game", "emulator"].includes(r.kind) || !r.frozen || r.closing);
    return !busy && !store.state.foreground && common();
  }

  // What should play now: "", "video", "av", "audio" or "silent" (sound wanted, but check run or without a sound track)
  function wanted(t) {
    const v = videoAllowed();
    const m = musicAllowed();
    if (v && m && t && t.av && !sound.muted) return "av";
    if (v) return "video";
    if (m && t && t.audio && !sound.muted) return "audio";
    if (m && (sound.muted || !t || !t.audio)) return "silent";
    return "";
  }

  // ---------------------------------------------------------------- Tearing down
  function release(elm) {
    elm.pause();
    elm.removeAttribute("src");
    elm.load();                    // closes the connection to the trailer service
  }

  function releaseVideo() {
    clearTimeout(fadeTimer);
    fadeTimer = null;
    release(video);
    el.hidden = true;
  }

  function releaseAudio() {
    clearInterval(rampTimer);
    rampTimer = null;
    release(audio);
  }

  // Volume softly to target, then then(); setInterval instead of animation: sound needs no picture
  function ramp(elm, target, ms, then) {
    clearInterval(rampTimer);
    const from = elm.volume;
    const t0 = performance.now();
    rampTimer = setInterval(() => {
      const p = Math.min(1, (performance.now() - t0) / Math.max(1, ms));
      elm.volume = Math.max(0, Math.min(1, from + (target - from) * p));
      if (p >= 1) { clearInterval(rampTimer); rampTimer = null; if (then) then(); }
    }, 50);
  }

  // Back to the picture or silence: fade out picture, fade out sound, then release (the decoder otherwise holds memory)
  function stop(state = "stopped") {
    serial += 1;
    clearTimeout(restTimer);
    restTimer = null;
    clearInterval(guard);
    guard = null;
    if (stats.state !== "idle") setState(state);
    if (stats.music !== "idle") setMusic(state);
    const was = mode;
    const elm = media;
    mode = "";
    media = null;
    info = null;
    music = false;
    tail = false;
    if (playing || el.classList.contains("is-on")) {
      playing = false;
      el.classList.remove("is-on");
      if (was === "av") ramp(video, 0, cssMs("--t-bd-fade"));
      clearTimeout(fadeTimer);
      fadeTimer = setTimeout(releaseVideo, cssMs("--t-bd-fade") + 50);
    } else if (video.getAttribute("src")) {
      releaseVideo();
    } else {
      el.hidden = true;
    }
    if (elm === audio && audio.getAttribute("src")) ramp(audio, 0, cssMs("--t-bd-fade"), releaseAudio);
    else if (audio.getAttribute("src")) releaseAudio();
  }

  // Discard: it is over for this entry, still image
  function fail(why) {
    done = stats.id;
    stop("failed");
    stats.error = el.dataset.error = why;
  }

  // ---------------------------------------------------------------- Loading and playing
  function play(elm, mine, again = true) {
    elm.play().catch((e) => {
      if (mine !== serial) return;
      if (again) { setTimeout(() => { if (mine === serial) play(elm, mine, false); }, RETRY_MS); return; }
      fail(String((e && e.message) || e));
    });
  }

  // Watchdog: no first frame, stalled time, too long
  function watch(mine) {
    clearInterval(guard);
    began = performance.now();
    lastTime = -1;
    guard = setInterval(() => {
      if (mine !== serial || !media) { clearInterval(guard); guard = null; return; }
      const now = performance.now();
      const t = media.currentTime || 0;
      if (t > lastTime + 0.05) { lastTime = t; began = now; }
      const started = stats.state === "playing" || stats.music === "playing";
      if (!started && now - began > START_MS) { fail("start-timeout"); return; }
      if (started && now - began > STALL_MS) { fail("stalled"); return; }
      const seconds = Number(info && info.seconds) || 0;
      if (seconds > 0 && t > seconds + OVER_S) fail("too-long");
    }, 1000);
  }

  async function start(target) {
    const mine = ++serial;
    const same = () => mine === serial && entry && entry.id === target.id;
    if (!videoAllowed() && !musicAllowed()) return;
    stats.id = target.id;
    const askVideo = videoAllowed();
    const askMusic = musicAllowed();
    if (askVideo) setState("loading", "");
    if (askMusic) setMusic("loading");
    const r = await (opts.source ? opts.source(target) : gameTrailer(target.id));
    if (!same()) return;
    const t = r && r.ok && r.trailer ? r.trailer : null;
    if (!t || !t.video) {
      if (askVideo) setState("none");
      if (askMusic) setMusic("none");
      done = target.id;
      return;
    }
    const m = wanted(t);
    if (!m) { setState("idle"); setMusic("idle"); return; }
    if (!askVideo && stats.state !== "idle") setState("idle");
    info = t;
    mode = m;
    tail = false;
    // Sound wanted, but check run (?mute=1) or without a sound track: the music only counts its state
    if (m === "silent" || (m === "video" && musicAllowed())) {
      music = true;
      setMusic(t.audio ? "silent" : "none");
      if (m === "silent") return;
    }
    if (m === "video" || m === "av") {
      if (!attach()) { setState("failed", "attach"); done = target.id; return; }
      clearTimeout(fadeTimer);
      el.hidden = false;
      media = video;
      video.muted = m !== "av";
      video.volume = m === "av" ? 0 : 1;
      if (m === "av") setMusic("starting");
      video.src = m === "av" ? t.av : t.video;
      setState("starting");
    } else if (m === "audio") {
      media = audio;
      audio.volume = 0;
      audio.src = t.audio;
      setMusic("starting");
    }
    if (media) { watch(mine); play(media, mine); }
  }

  // A picture is there: fade in (before that a black box would sit above the background); the sound fades in
  video.addEventListener("playing", () => {
    if (media !== video || stats.state !== "starting") return;
    playing = true;
    setState("playing");
    el.classList.add("is-on");
    if (mode === "av") { music = true; setMusic("playing"); ramp(video, level(), MUSIC_IN_MS); }
  });
  audio.addEventListener("playing", () => {
    if (media !== audio || stats.music !== "starting") return;
    music = true;
    setMusic("playing");
    ramp(audio, level(), MUSIC_IN_MS);
  });
  const onTime = (elm) => () => {
    if (media !== elm || !music || tail || (mode !== "av" && mode !== "audio")) return;
    const seconds = Number(info && info.seconds) || elm.duration || 0;
    if (seconds && seconds - elm.currentTime < MUSIC_TAIL_S) { tail = true; ramp(elm, 0, MUSIC_TAIL_S * 1000); }
  };
  video.addEventListener("timeupdate", onTime(video));
  audio.addEventListener("timeupdate", onTime(audio));
  // End: back to the picture or silence, not restarted for this entry (only again after a change)
  for (const elm of [video, audio]) {
    elm.addEventListener("ended", () => { if (media === elm) { done = stats.id; stop("ended"); } });
    elm.addEventListener("error", () => {
      if (media !== elm || !elm.getAttribute("src")) return;
      fail("media " + (elm.error ? elm.error.code : "?"));
    });
  }

  const busy = () => !!(media || restTimer || mode || stats.state === "loading" || stats.music === "loading");

  function arm() {
    clearTimeout(restTimer);
    restTimer = null;
    if (!wantsInfo(entry) || done === entry.id || (!videoAllowed() && !musicAllowed())) return;
    const target = entry;
    restTimer = setTimeout(() => { restTimer = null; if (entry === target) start(target); }, REST_MS);
  }

  // State changed (visible, settings, screen, running apps): stop, switch or wait
  function sync() {
    if (mode) {
      const m = wanted(info);
      if (m !== mode) { stop(); if (m) arm(); return; }
      if (music && (mode === "av" || mode === "audio") && !rampTimer && !tail) media.volume = level();
      return;
    }
    if (!videoAllowed() && !musicAllowed()) { if (busy()) stop(); return; }
    if (!busy()) arm();
  }

  const unsub = store.subscribe(["visible", "ui", "trailers", "game_music", "background", "foreground", "saver", "running"], sync);
  // Screen change: the router sets inert and hidden only after the event
  const onScreen = () => setTimeout(sync, 0);
  document.addEventListener("couch-screen-change", onScreen);
  el.hidden = true;

  return {
    el,
    // New entry in the hub: old video and old sound gone, wait out the rest time for the new one
    setEntry(next) {
      if (entry && next && entry.id === next.id) { entry = next; return; }
      entry = next || null;
      done = "";
      stop();
      setState("idle");
      setMusic("idle");
      attach();
      arm();
      // New screen (game page): it only hangs in the stack after create(), before that it is not "on top"
      setTimeout(sync, 0);
    },
    sync,
    stop,
    get stats() {
      return { ...stats, mode, playing, music, time: (media && media.currentTime) || 0, width: video.videoWidth, height: video.videoHeight,
        seconds: (info && info.seconds) || 0 };
    },
    destroy() { unsub(); document.removeEventListener("couch-screen-change", onScreen); stop(); releaseVideo(); releaseAudio(); },
  };
}
