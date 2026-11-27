// Trailers and images in fullscreen (store, E132). Left/Right pages through trailers and images; Cross pauses a trailer
// or resumes it (on an image: closes), Circle closes, long PS leads to Home anyway (layers close
// on screen change). A trailer plays large with sound as a stream from the core (game.trailer {appid, movie, full}),
// as loud as the operation sounds; with ?mute=1 (test runs) silent. Nothing lies on the disk or as a blob in
// memory. If no picture arrives within START_MS or the time STALL_MS stands still, it is discarded (a sentence instead of a picture); at the end
// the view closes. Page invisible or an app in front: the view closes.
// items: [{kind: "video", name, load: () => Promise<Adresse | null>} | {kind: "image", src}]
import { h, icon } from "../core/dom.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { openLayer } from "./layer.js";

const START_MS = 10000;
const STALL_MS = 8000;

export function mediaViewer({ items, start = 0 }) {
  const total = Array.isArray(items) ? items.length : 0;
  if (!total) return null;
  let i = Math.max(0, Math.min(total - 1, Number(start) || 0));
  let serial = 0;
  let guard = null;
  const img = h("img.ex-image.is-fill", { alt: "" });
  const video = h("video.ex-image.is-fill.mv-video", { playsinline: true, preload: "auto", disablepictureinpicture: true });
  const state = h("div.mv-state", { hidden: true }, icon("play"));
  const cap = h("div.ex-caption.ell");
  const stage = h("div.mv-stage", img, video, state);
  // Test helper (window.__gameinfoShot): what the view is doing right now
  const stats = { i, kind: "", state: "idle", error: "" };

  function setState(s, error = "") {
    stats.state = s;
    stats.error = error;
    stage.dataset.state = s;
  }

  function volume() {
    const raw = Number(store.ui.soundVolume ?? 60);
    return Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 60)) / 100;
  }

  function releaseVideo() {
    clearInterval(guard);
    guard = null;
    video.pause();
    video.removeAttribute("src");
    video.load();                  // closes the connection to the trailer service
  }

  function failed(why) {
    releaseVideo();
    setState("failed", why);
    video.hidden = true;
    state.hidden = true;
    cap.textContent = S.stTrailerFailed;
  }

  function watch(mine) {
    let last = -1;
    let since = performance.now();
    clearInterval(guard);
    guard = setInterval(() => {
      if (mine !== serial) { clearInterval(guard); return; }
      const now = performance.now();
      if (video.paused && stats.state === "paused") { since = now; return; }
      if (video.currentTime > last + 0.05) { last = video.currentTime; since = now; }
      if (now - since > (stats.state === "playing" ? STALL_MS : START_MS)) failed(stats.state === "playing" ? "stalled" : "start-timeout");
    }, 1000);
  }

  async function show() {
    const mine = ++serial;
    const it = items[i];
    stats.i = i;
    stats.kind = it.kind;
    releaseVideo();
    state.hidden = true;
    if (it.kind === "video") {
      img.hidden = true;
      img.removeAttribute("src");
      video.hidden = false;
      cap.textContent = fmt(S.stTrailerOf, { name: it.name || S.stTrailer, n: i + 1, total });
      setState("loading");
      let url = null;
      try { url = await it.load(); } catch (e) { url = null; }
      if (mine !== serial) return;
      if (!url) { failed("none"); return; }
      video.muted = sound.muted;
      video.volume = volume();
      video.src = url;
      setState("starting");
      watch(mine);
      video.play().catch(() => { if (mine === serial) setTimeout(() => { if (mine === serial) video.play().catch(() => failed("play")); }, 300); });
      return;
    }
    setState("image");
    video.hidden = true;
    img.hidden = false;
    img.src = it.src;
    cap.textContent = fmt(S.stImageOf, { n: i + 1, total });
  }

  video.addEventListener("playing", () => { if (stats.kind === "video") { setState("playing"); state.hidden = true; } });
  video.addEventListener("pause", () => { if (stats.state === "playing") { setState("paused"); state.hidden = false; } });
  video.addEventListener("ended", () => { if (stats.kind === "video" && video.getAttribute("src")) layer.close(); });
  video.addEventListener("error", () => { if (stats.kind === "video" && video.getAttribute("src")) failed("media " + (video.error ? video.error.code : "?")); });

  const layer = openLayer({
    panel: h("div.ex-viewer.mv-viewer", stage, cap), cls: "ex-viewer-layer",
    onPad(button, ev) {
      if ((button === "left" || button === "right") && total > 1) {
        i = (i + (button === "right" ? 1 : total - 1)) % total;
        sound.play("focus", { repeat: ev && ev.repeat });
        show();
        return true;
      }
      if (button === "cross") {
        if (stats.kind !== "video" || stats.state === "failed") { layer.close(); return true; }
        if (video.paused) video.play().catch(() => {}); else video.pause();
        return true;
      }
      return false;
    },
    onClose() { serial += 1; releaseVideo(); unsub(); },
  });
  // Page no longer visible (also under the screen saver, store.visible) or an app in front: sound off, view closed
  const unsub = store.subscribe(["visible", "foreground", "saver"], () => {
    if (store.visible === false || store.state.foreground) layer.close();
  });
  layer.stats = stats;
  layer.video = video;
  show();
  return layer;
}
