// Small DOM helpers: h() builds elements, icon() an icon from icons.svg.

const SVG_NS = "http://www.w3.org/2000/svg";

// h("div.class#id", {attr}, ...children)  – children: nodes, text, lists; null/false is skipped
export function h(spec, attrs, ...children) {
  const m = /^([a-z0-9]+)?((?:[.#][\w-]+)*)$/i.exec(spec) || [];
  const el = document.createElement(m[1] || "div");
  for (const part of (m[2] || "").match(/[.#][\w-]+/g) || []) {
    if (part[0] === ".") el.classList.add(part.slice(1)); else el.id = part.slice(1);
  }
  if (attrs && (attrs instanceof Node || typeof attrs !== "object" || Array.isArray(attrs))) {
    children.unshift(attrs);
    attrs = null;
  }
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className += (el.className ? " " : "") + value;
    else if (key === "text") el.textContent = value;
    else if (key === "style" && typeof value === "object") for (const [k, v] of Object.entries(value)) el.style.setProperty(k, v);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.firstChild.remove();
  return el;
}

export function icon(name, cls) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "ic" + (cls ? " " + cls : ""));
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", "#" + name);
  svg.append(use);
  return svg;
}

// Key hint (in .hints at the bottom right): pad icon ("btn-cross") or the label as a keycap ("OPTIONS",
// "L2 R2"). One building block for all screens (previously seven identical versions)
export function hint(glyph, text) {
  return h("div.hint", glyph.startsWith("btn-") ? icon(glyph) : h("span.keycap", { text: glyph }), h("span", { text }));
}

// Switch an icon afterwards (e.g. sound on/off)
export function setIcon(svg, name) {
  const use = svg.querySelector("use");
  if (use) use.setAttribute("href", "#" + name);
}

// The icons live as a sprite in the document so that <use href="#name"> draws without a further fetch
export async function loadIcons(url = "icons.svg") {
  if (document.getElementById("sprite")) return;
  const text = await (await fetch(url)).text();
  const doc = new DOMParser().parseFromString(text, "image/svg+xml");
  const svg = document.importNode(doc.documentElement, true);
  svg.id = "sprite";
  svg.removeAttribute("style");
  document.body.prepend(svg);
}

// Load the styling of a part once on demand (css/<part>.css, not in index.html): trophies, sections and trailer of the hub
export function ensureStyle(part) {
  if (document.querySelector('link[data-part="' + part + '"]')) return;
  document.head.append(h("link", { rel: "stylesheet", href: "css/" + part + ".css", "data-part": part }));
}

// Time token from tokens.css in milliseconds (numeric values live only there)
const msCache = new Map();
export function cssMs(name) {
  if (!msCache.has(name)) {
    const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    const value = parseFloat(raw) || 0;
    msCache.set(name, /ms$/.test(raw) ? value : value * 1000);
  }
  return msCache.get(name);
}

// Length token (rem) in real pixels of the current resolution
export function cssPx(name) {
  const root = getComputedStyle(document.documentElement);
  const raw = root.getPropertyValue(name).trim();
  const value = parseFloat(raw) || 0;
  return /rem$/.test(raw) ? value * parseFloat(root.fontSize) : value;
}

// Position of an element as if its screen were already at rest: during the transition the
// screen is slightly enlarged, so panels aligned to it would otherwise sit slightly off
export function settledRect(el) {
  const r = el.getBoundingClientRect();
  const screen = el.closest(".screen");
  if (!screen) return r;
  const m = new DOMMatrixReadOnly(getComputedStyle(screen).transform);
  if (m.a === 1 && m.d === 1) return r;
  const s = screen.getBoundingClientRect();
  const cx = s.left + s.width / 2;
  const cy = s.top + s.height / 2;
  const left = cx + (r.left - cx) / m.a;
  const top = cy + (r.top - cy) / m.d;
  const width = r.width / m.a;
  const height = r.height / m.d;
  return { left, top, width, height, right: left + width, bottom: top + height };
}

export function reducedMotion() {
  return document.documentElement.classList.contains("reduce-motion");
}

// Waits for the end of a transition (via the time from the tokens, not via transitionend:
// the event does not fire if the surface is not being painted)
export function after(tokenOrMs, fn) {
  const ms = typeof tokenOrMs === "number" ? tokenOrMs : (reducedMotion() ? cssMs("--t-reduced") : cssMs(tokenOrMs));
  return setTimeout(fn, ms);
}

// Hue for placeholders from a text (stable per title)
export function hueOf(text) {
  let hash = 7;
  for (const ch of String(text || "")) hash = (hash * 31 + ch.codePointAt(0)) % 360;
  return hash;
}

// Set a class for the initial state and remove it on the next frame: starts the transition
export function enter(el, cls = "is-enter") {
  el.classList.add(cls);
  void el.offsetWidth;
  requestAnimationFrame(() => el.classList.remove(cls));
  // If nothing is being painted right now (window covered), finish anyway
  setTimeout(() => el.classList.remove(cls), 50);
}

// Bytes as a formatted size ("12,6 GB", German style); empty for 0 or garbage
// Decimal separator by the page language (?lang=, like strings.js; 2026-10-25)
export const DECIMAL = typeof location !== "undefined" && new URLSearchParams(location.search).get("lang") === "en" ? "." : ",";

export function sizeText(bytes) {
  let value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  const text = i < 2 ? String(Math.round(value)) : (value >= 100 ? String(Math.round(value)) : value.toFixed(1).replace(".", DECIMAL));
  return text + " " + units[i];
}

// Waits until an image is loaded and decoded (for switching without flicker). Returns false
// if the image does not exist.
export async function decoded(img) {
  try { await img.decode(); return true; } catch (e) { return img.complete && img.naturalWidth > 0; }
}

// Grid with a fixed column count (store, library), scrolled in whole rows: the row of the
// element at position index stays within the two fully visible ones. Returns the new top row
// (index < 0: all the way to the top). One building block instead of a version per screen (E99).
export function gridTop(index, cols, top) {
  if (index < 0) return 0;
  const row = Math.floor(index / cols);
  if (row < top) return row;
  return row > top + 1 ? row - 1 : top;
}

// Placeholders pulse on one shared clock (css/base.css skel-pulse, 1.4 s): a bar created later, e.g. when the focus moves
// to another game, continues the pulse instead of starting over. `lag` staggers the bars (ms).
export function skelDelay(lag = 0) {
  const cycle = 1400;
  return "-" + ((((performance.now() - lag) % cycle) + cycle) % cycle).toFixed(0) + "ms";
}
