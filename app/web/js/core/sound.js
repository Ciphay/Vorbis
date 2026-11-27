// UI sounds through Web Audio. The files live in web/sounds/ (purely synthetic,
// see sounds/make-sounds.sh) and as a sound pack in web/sounds/<pack>/ (E58: "vorbis", a copy from
// a Decky pack ("Vorbis OS Sounds"); setting audio.ui_pack, arrives as state.ui.soundPack). If the pack lacks a
// sound, our own one is used; if its folder is missing (E104: never in the package), all our own sounds are used. Rules per 07 section 7:
// - while a direction is held: at most every 60 ms and 6 dB quieter,
// - no sound while the UI is not in front; only "toast" may always play,
// - volume and on/off come from the settings (state.ui).
// With ?mute=1 no AudioContext is ever created (test runs must not make anything audible).
import { on, params, role } from "./bridge.js";
import { store } from "./store.js";

export const SOUND_NAMES = [
  "focus", "edge", "select", "back", "tab", "toggle-on", "toggle-off",
  "overlay-open", "overlay-close", "toast", "launch", "error",
];
// Long sounds outside the list (the check requires short ones there): only our own, never from a
// pack, and not when preloading. play() returns a handle {stop(fadeMs)} for them (E103: when the
// intro is skipped the sound fades out in 250 ms). "intro": start animation (E103, components/intro.js)
export const LONG_SOUNDS = ["intro"];
// Which sounds a pack provides (so the page never asks for a file that does not exist)
const PACKS = { vorbis: SOUND_NAMES.filter((n) => n !== "error") };
// packs whose files are missing here (E104). The core then already reports "couch" (settings/audio.ui_pack);
// if the state nevertheless names a missing pack (fake, stale state), the page notices at the first
// missing sound and uses our own from then on
const missingPacks = new Set();
const HOLD_GAP_MS = 60;
const HOLD_GAIN = 0.5;          // −6 dB
const SLEEP_MS = 20000;         // how long after the last sound the output stays open
const muted = params.get("mute") === "1";

let ctx = null;
let master = null;
const buffers = new Map();      // Adresse -> AudioBuffer
const loading = new Map();      // Adresse -> Promise
let lastFocusAt = 0;
let edgeHeld = false;           // the edge was already struck during this hold
let sleepTimer = null;
const played = [];              // the last play requests, for checks (also when muted)
// Diagnostics on the TV (2026-10-18: "no sounds", while the settings sound test played): per reason
// at most one line per minute in home.log (the page console)
const noted = new Map();
function note(key, text) {
  const now = performance.now();
  if (now - (noted.get(key) || -1e9) < 60000) return;
  noted.set(key, now);
  console.warn("Sounds: " + text);
}

// Proof that the output really runs: the context clock advances. After the sound service was restarted, or while the
// sink sleeps, a context can report "running" and stay silent: the sounds then pile up and all play at once when
// another program (a game) wakes the sink. A dead context is rebuilt (decoded buffers stay valid).
let verifiedAt = -1e9;
async function alive(c) {
  if (performance.now() - verifiedAt < 20000) return true;
  const t0 = c.currentTime;
  await new Promise((done) => setTimeout(done, 150));
  if (c.currentTime > t0) { verifiedAt = performance.now(); return true; }
  return false;
}

function rebuild(why) {
  const old = ctx;
  ctx = null;
  master = null;
  verifiedAt = -1e9;
  if (old) old.close().catch(() => {});
  console.warn("Sounds: output rebuilt (" + why + ")");
}

function context() {
  if (muted) return null;
  if (!ctx) {
    const Ctor = window.AudioContext || window.webkitAudioContext;
    if (!Ctor) return null;
    ctx = new Ctor({ latencyHint: "interactive" });
    master = ctx.createGain();
    master.connect(ctx.destination);
    console.info("Sounds: output created (" + ctx.state + ", " + ctx.sampleRate + " Hz, pack " + (currentPack() || "built-in") + ")");
    ctx.onstatechange = () => { if (ctx.state !== "suspended") console.info("Sounds: output " + ctx.state); };
  }
  return ctx;
}

// At rest the page keeps no audio output open: the context sleeps and wakes up for the next sound
function snooze() {
  clearTimeout(sleepTimer);
  sleepTimer = setTimeout(() => { if (ctx && ctx.state === "running") ctx.suspend().catch(() => {}); }, SLEEP_MS);
}

// "" = our own sounds ("couch", also with a missing or unknown value; until E104 this was "vorbis")
function currentPack() {
  const p = (store.state.ui || {}).soundPack;
  return PACKS[p] && !missingPacks.has(p) ? p : "";
}

function urlFor(name, pack = currentPack()) {
  if (LONG_SOUNDS.includes(name)) return "sounds/" + name + ".wav";
  return pack && PACKS[pack].includes(name) ? "sounds/" + pack + "/" + name + ".wav" : "sounds/" + name + ".wav";
}

async function fetchBytes(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error("Ton fehlt: " + url);
  return res.arrayBuffer();
}

// Bytes of a sound {bytes, own}: from the pack; if the file is missing there, our own sound (and the pack
// counts as not present from then on)
async function soundBytes(name, pack) {
  const own = urlFor(name, "");
  const url = urlFor(name, pack);
  if (url === own) return { bytes: await fetchBytes(own), own: true };
  try {
    return { bytes: await fetchBytes(url), own: false };
  } catch (e) {
    if (!missingPacks.has(pack)) {
      missingPacks.add(pack);
      console.warn("Sounds: pack " + pack + " is missing (" + (e && e.message || e) + "), using the built-in ones");
    }
    return { bytes: await fetchBytes(own), own: true };
  }
}

function load(name) {
  const pack = currentPack();
  const url = urlFor(name, pack);
  if (buffers.has(url)) return Promise.resolve(buffers.get(url));
  if (!loading.has(url)) {
    const c = context();
    if (!c) return Promise.resolve(null);
    loading.set(url, soundBytes(name, pack)
      .then((got) => c.decodeAudioData(got.bytes))
      .then((buf) => { buffers.set(url, buf); return buf; })
      .catch((e) => { console.warn("Ton " + name + ": " + e.message); return null; }));
  }
  return loading.get(url);
}

// Settings "UI sounds" and "Sound volume" (audio.ui_sounds, audio.ui_volume):
// the core delivers them as state.ui.sounds and state.ui.soundVolume (0…100)
function settings() {
  const ui = store.state.ui || {};
  const raw = Number(ui.soundVolume ?? 60);
  return { enabled: ui.sounds !== false, volume: Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 60)) / 100 };
}

// Audition: when the sound volume changes (slider in the settings), a sound plays briefly
// at the new volume. At most every 150 ms, otherwise it rattles while the slider is held.
let lastVolume = null;
let lastPreviewAt = 0;
let lastPack = null;
function watchSettings() {
  store.subscribe(["ui"], () => {
    const cfg = settings();
    const key = cfg.enabled ? cfg.volume : -1;
    if (lastVolume !== null && key !== lastVolume && key > 0 && performance.now() - lastPreviewAt > 150) {
      lastPreviewAt = performance.now();
      play("focus");
    }
    lastVolume = key;
    // Another sound pack: load its sounds and let them be heard once
    const pack = currentPack();
    if (lastPack !== null && pack !== lastPack) {
      if (!muted) for (const name of SOUND_NAMES) load(name);
      if (cfg.enabled && cfg.volume > 0) play("select");
    }
    lastPack = pack;
  });
  const cfg = settings();
  lastVolume = cfg.enabled ? cfg.volume : -1;
  lastPack = currentPack();
}

// May a sound play right now? Home is silent while an app is in front; the overlay
// plays only when it is being operated.
function allowed(name) {
  if (name === "toast") return true;
  // When the core opens a view in the overlay, its state (overlay "active", visible) follows only
  // afterwards (shell.open_view): with the old state this sound failed every time (home.log)
  if (role === "overlay" && name === "overlay-open") return true;
  if (!store.visible) return false;
  if (role === "home") return !store.state.foreground;
  return store.state.overlay === "active" || store.state.overlay === undefined;
}

// Handle for a long sound (E103): stop(fadeMs) fades it out through its own GainNode and stops
// it. If stop() arrives before the sound is decoded, it never starts.
function longHandle() {
  let src = null;
  let gain = null;
  const handle = {
    stopped: false,
    attach(s, g) { src = s; gain = g; },
    stop(fadeMs = 0) {
      if (handle.stopped) return;
      handle.stopped = true;
      if (!src || !ctx) return;
      const now = ctx.currentTime;
      const end = now + Math.max(0, fadeMs) / 1000;
      try {
        gain.gain.cancelScheduledValues(now);
        gain.gain.setValueAtTime(gain.gain.value, now);
        gain.gain.linearRampToValueAtTime(0, end);
        src.stop(end + 0.02);
      } catch (e) {
        note("stop", "Sound cannot be stopped: " + (e && e.message || e));
      }
    },
  };
  return handle;
}

function play(name, opts = {}) {
  if (!name) return false;
  // Edge: when a direction is held, bump only once, do not hum in time with the repeat
  // (07 2.2). Any other sound (focus moved on) releases the edge again.
  if (name === "edge") {
    if (opts.repeat && edgeHeld) return false;
    edgeHeld = true;
  } else {
    edgeHeld = false;
  }
  const now = performance.now();
  let gain = 1;
  if (opts.repeat) {
    if (now - lastFocusAt < HOLD_GAP_MS) return false;
    gain = HOLD_GAIN;
  }
  if (name === "focus") lastFocusAt = now;
  const cfg = settings();
  if (!cfg.enabled || cfg.volume <= 0) { note("off", "off (setting " + cfg.enabled + ", volume " + cfg.volume + ")"); return false; }
  if (!allowed(name)) {
    note("hidden", "nicht erlaubt (" + name + ", sichtbar " + store.visible + ", vorn " + store.state.foreground + ", Overlay " + store.state.overlay + ")");
    return false;
  }
  played.push(name);
  if (played.length > 50) played.shift();
  const c = context();
  if (!c) return false;
  const handle = LONG_SOUNDS.includes(name) ? longHandle() : null;
  load(name).then(async (buf) => {
    if (!buf || !ctx) { note("nobuf", name + " nicht geladen"); return; }
    if (handle && handle.stopped) return;
    if (ctx.state !== "running") {
      // resume() may stay unanswered (Web Audio hangs): continue anyway after 1.5 s
      const ok = await Promise.race([
        ctx.resume().then(() => true, (e) => { note("resume", "Output cannot be started: " + (e && e.message || e)); return false; }),
        new Promise((done) => setTimeout(() => done(null), 1500)),
      ]);
      if (ok === false) return;
      if (ok === null) note("hang", "resume() antwortet nicht (" + ctx.state + ")");
      else if (ctx.state !== "running") note("state", "Ausgabe bleibt " + ctx.state + " nach resume()");
    }
    if (handle && handle.stopped) return;      // skipped during resume()
    if (!(await alive(ctx))) {
      rebuild("clock stood still");
      if (!context()) return;
      await Promise.race([ctx.resume().catch(() => {}), new Promise((done) => setTimeout(done, 1500))]);
      if (handle && handle.stopped) return;
    }
    snooze();
    const src = ctx.createBufferSource();
    const g = ctx.createGain();
    g.gain.value = cfg.volume * gain;
    src.buffer = buf;
    src.connect(g).connect(master);
    if (handle) handle.attach(src, g);
    src.start();
  });
  return handle || true;
}

// Decode all sounds once so that the first key press does not sound delayed
// (main.js calls this once after store.init: from here on the settings from state.ui apply too)
let watching = false;
function preload() {
  if (!watching) { watching = true; watchSettings(); on("audio.restarted", () => rebuild("sound service restarted")); }
  if (muted) return;
  for (const name of SOUND_NAMES) load(name);
  snooze();
}

// Check without an output device: decodes every file in an OfflineAudioContext. pack = "" checks
// our own sounds, otherwise those of the pack (missing ones there do not count) through the same path as
// playback: if the file is missing in the pack, own: true marks our own sound (E104)
async function selfTest(pack = "") {
  const Ctor = window.OfflineAudioContext || window.webkitOfflineAudioContext;
  const off = new Ctor(1, 4410, 44100);
  const out = {};
  for (const name of pack ? PACKS[pack] || [] : SOUND_NAMES) {
    try {
      const got = await soundBytes(name, pack);
      const buf = await off.decodeAudioData(got.bytes);
      let peak = 0;
      const data = buf.getChannelData(0);
      for (let i = 0; i < data.length; i++) peak = Math.max(peak, Math.abs(data[i]));
      out[name] = { ms: Math.round(buf.duration * 1000), peak: Math.round(peak * 1000) / 1000, ...(pack && got.own ? { own: true } : {}) };
    } catch (e) {
      out[name] = { error: String(e && e.message || e) };
    }
  }
  return out;
}

// Load and decode one sound early (the intro waits for it so that picture and sound
// start together). Muted or without output: null
function prepare(name) {
  return muted ? Promise.resolve(null) : load(name);
}

export const sound = { play, prepare, preload, selfTest, played, get muted() { return muted; }, get pack() { return currentPack(); } };
