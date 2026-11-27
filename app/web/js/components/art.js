// Image of a library entry: tile (art.tile, square) or cover (art.cover, portrait),
// otherwise a system tile with an icon (apps) or a placeholder with a gradient derived from the title.
// Images switch without flicker: the new one is inserted only once it is decoded; until then
// whatever was there stays (placeholder or old image).
import { h, icon, hueOf, decoded } from "../core/dom.js";
import { S } from "../core/strings.js";
import { store } from "../core/store.js";

const APP_ICONS = {
  "app:youtube": "tv", "app:kodi": "film", "app:browser": "globe", "app:desktop": "desktop",
  "app:emudeck": "emulator", "app:claude": "terminal",
};
const SOURCE_ICONS = { switch: "emulator", wiiu: "emulator", steam: "steam" };

export function entryIcon(entry) {
  if (!entry) return "gamepad";
  if (entry.icon) return entry.icon;
  return APP_ICONS[entry.id] || (entry.kind === "app" ? "apps" : SOURCE_ICONS[entry.source] || "gamepad");
}

// Address for an image kind. kind "tile": tile row, thumbnails; "cover": library grid.
// If the matching variant is missing, the other one fills in (shape says which one it turned out to be).
function pick(entry, kind) {
  const art = (entry && entry.art) || {};
  if (kind === "cover") return art.cover ? { src: art.cover, shape: "portrait" } : art.tile ? { src: art.tile, shape: "square" } : null;
  return art.tile ? { src: art.tile, shape: "square" } : art.cover ? { src: art.cover, shape: "portrait" } : null;
}

// Does the image shown for this surface already carry the title and badge itself? That holds for
// the placeholders the core generates (art.generated, docs/RPC.md) and for our own
// image-less placeholder (title as text). Then the page overlays neither name nor badge.
export function titledArt(entry, kind = "tile") {
  if (!entry || entry.system) return false;
  const found = pick(entry, kind);
  if (!found) return true;
  const generated = Array.isArray(entry.art && entry.art.generated) ? entry.art.generated : [];
  return generated.includes(found.shape === "portrait" ? "cover" : "tile");
}

function fallback(box, entry, withTitle) {
  box.replaceChildren();
  box.classList.remove("is-ph", "is-sys", "has-img", "is-square", "is-wait");
  const art = (entry && entry.art) || {};
  if (entry && (entry.kind === "app" || entry.system)) {
    box.classList.add("is-sys");
    if (art.icon) {
      const img = h("img.art-appicon", { alt: "", decoding: "async" });
      img.addEventListener("error", () => { img.replaceWith(icon(entryIcon(entry))); }, { once: true });
      img.src = art.icon;
      box.append(img);
    } else {
      box.append(icon(entryIcon(entry)));
    }
    return;
  }
  box.classList.add("is-ph");
  box.style.setProperty("--hue", hueOf(entry ? entry.title : ""));
  if (withTitle && entry) box.append(h("div.art-title", { text: entry.title }));
}

// Inserts the image once it is decoded. A later call for the same surface wins.
async function show(box, found) {
  const img = h("img", { alt: "", decoding: "async", draggable: "false" });
  img.src = found.src;
  box.dataset.src = found.src;
  box.dataset.pending = found.src;
  const ok = await decoded(img);
  if (box.dataset.pending !== found.src) return;       // meanwhile a different image has been requested
  delete box.dataset.pending;
  if (!ok) {
    // Image is missing or broken: placeholder, unless an older image is already showing
    if (!box.classList.contains("has-img")) { delete box.dataset.src; fallback(box, box.artEntry, box.artOpts.withTitle); }
    return;
  }
  place(box, img, found);
}

function place(box, img, found) {
  box.classList.remove("is-ph", "is-sys", "is-wait");
  box.classList.add("has-img");
  // Square tile in a portrait surface: image on top, the title fills the rest
  const square = box.artOpts.kind === "cover" && found.shape === "square" && box.artEntry && !box.artEntry.system;
  box.classList.toggle("is-square", !!square);
  // If the tile already carries its title in the image (core placeholder), it is not repeated below
  const cap = square && !titledArt(box.artEntry, "cover");
  box.replaceChildren(...[img, cap ? h("div.art-cap", { text: box.artEntry.title }) : null].filter(Boolean));
}

// Load only, do not decode: for surfaces just outside the viewport. An image inserted this way
// is decoded only when it gets painted.
function attach(box, found) {
  const img = h("img", { alt: "", decoding: "async", draggable: "false" });
  box.dataset.src = found.src;
  box.dataset.pending = found.src;
  img.addEventListener("load", () => {
    if (box.dataset.pending !== found.src) return;
    delete box.dataset.pending;
    place(box, img, found);
  }, { once: true });
  img.addEventListener("error", () => {
    if (box.dataset.pending !== found.src) return;
    delete box.dataset.pending;
    if (!box.classList.contains("has-img")) { delete box.dataset.src; fallback(box, box.artEntry, box.artOpts.withTitle); }
  }, { once: true });
  img.src = found.src;
}

function setDim(box, entry) {
  // Steam games without local files (purchased, not installed) appear normal: they are installed from the library itself
  box.classList.toggle("is-dim", !!entry && entry.source !== "steam" && (entry.available === false || entry.installed === false));
}

// opts: withTitle (title on the placeholder), kind ("tile" | "cover"), lazy (load the image only via loadArt)
export function artBox(entry, opts = {}) {
  const box = h("div.art");
  box.artOpts = { withTitle: opts.withTitle !== false, kind: opts.kind || "tile" };
  box.artEntry = entry;
  setDim(box, entry);
  const found = pick(entry, box.artOpts.kind);
  if (found) {
    // While the image loads, the surface stays calmly dark (no placeholder that would vanish right away)
    box.artShape = found.shape;
    box.classList.add("is-wait");
    if (opts.lazy) box.dataset.lazy = found.src; else show(box, found);
  } else {
    fallback(box, entry, box.artOpts.withTitle);
  }
  return box;
}

// Lazily loaded surface: load now (it has moved close to the viewport).
// decode false: load only (just outside the viewport), true: load and decode.
export function loadArt(box, { decode = true } = {}) {
  const src = box && box.dataset.lazy;
  if (!src) return;
  delete box.dataset.lazy;
  if (decode) show(box, { src, shape: box.artShape }); else attach(box, { src, shape: box.artShape });
}

// Syncs an existing surface with the entry's new state (lib.changed, reason "art"):
// swaps only if the address has changed.
export function updateArt(box, entry) {
  if (!box || !box.artOpts) return;
  box.artEntry = entry;
  setDim(box, entry);
  const found = pick(entry, box.artOpts.kind);
  const now = box.dataset.lazy || box.dataset.src || "";
  if ((found ? found.src : "") === now) return;
  if (!found) {
    delete box.dataset.src; delete box.dataset.lazy; delete box.dataset.pending;
    fallback(box, entry, box.artOpts.withTitle);
    return;
  }
  box.artShape = found.shape;
  if (box.dataset.lazy) box.dataset.lazy = found.src; else show(box, found);
}

export function badge(text, cls) {
  return text ? h("span.badge" + (cls ? "." + cls : ""), { text }) : null;
}

// State of an entry for badges: running, not installed, not available
export function stateOf(entry) {
  if (!entry || entry.system) return "";
  if (entry.installed === false) return "not-installed";
  if (entry.available === false && !(entry.tags || []).includes("needs-exe")) return "unavailable";
  if (entry.running || store.isRunning(entry.id)) return "running";
  return "";
}

const STATE_TEXT = { "not-installed": S.notInstalled, unavailable: S.unavailable, running: S.markRunning };

// Small marks next to the title: FSR 4, VR, state. The source's badge is built by badge().
export function marks(entry, { withState = true } = {}) {
  if (!entry || entry.system) return [];
  const tags = entry.tags || [];
  const out = [];
  if (tags.includes("fsr4") || tags.includes("fsr4-upgrade")) out.push(h("span.mark", { text: S.markFsr }));
  if (tags.includes("vr")) out.push(h("span.mark", { text: S.markVr }));
  const state = withState ? stateOf(entry) : "";
  if (state) out.push(h("span.mark.is-" + state, { text: STATE_TEXT[state] }));
  return out;
}
