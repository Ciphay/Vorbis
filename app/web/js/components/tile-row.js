// Tile row of Home (07 section 2.2). The focus tile always stands at x=172; the row
// glides underneath. Each tile is a 168 box, the small ones are shrunk with transform:
// only transform is moved (position from --d = distance to the focus tile, computed in CSS).
//
// Focus is attached to the entry (its id), not to the position: when the list is rebuilt, it stays
// on the same entry. As long as nobody has moved the row, it stands on the entry that
// the caller names first (the last played game), even if the list was empty before.
// Tiles stay the same elements across rebuilds: a loaded image does not flicker.
//
// E128: when the focus returns to the focus tile from above (header) or below (hub), its ring contracts from
// outside onto the tile (base.css .is-ring-return). E129: the row tells the backdrop the images of its
// neighbours (±2) so that it decodes them in advance (backdrop.js preloadBackdrops); only the row currently visible.
import { h } from "../core/dom.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { artBox, updateArt } from "./art.js";
import { preloadBackdrops } from "./backdrop.js";
import { store } from "../core/store.js";
import { installJobFor, installPercent } from "./install-progress.js";

const NEAR = [1, -1, 2, -2];      // E129: neighbours in this order (the nearest first)
const RETURN_PAD = 1;             // E128: pixels of tolerance for the comparison "fully above / fully below"

// handlers: onChange(entry, index, {repeat}), onPress(entry)
export function createTileRow(handlers = {}) {
  const el = h("div.tile-row", { "data-focus-group": true });
  let entries = [];
  let tiles = [];
  let index = 0;
  let touched = false;            // has the user already moved the row?
  const nodes = new Map();        // Kennung -> Kachel
  let preloadQueued = false;

  // E129: preload the neighbours' images. Only after the running rebuild (Home then switches the other
  // row to is-off), and only if this row is the visible one
  function queuePreload() {
    if (preloadQueued) return;
    preloadQueued = true;
    setTimeout(() => {
      preloadQueued = false;
      if (el.classList.contains("is-off") || el.inert || !el.isConnected) return;
      const hero = (e) => (e && e.art && typeof e.art.hero === "string" ? e.art.hero : "");
      preloadBackdrops(NEAR.map((d) => hero(entries[index + d])).filter(Boolean), hero(entries[index]));
    }, 0);
  }

  // E128: focus arrives by position from the very top or bottom of the same area (not back from a menu or dialog).
  // The class applies until the tile is left (base.css: otherwise the ordinary fade-in would start over)
  el.addEventListener("nav-focus", (e) => {
    const tile = e.target;
    if (!tile.classList || !tile.classList.contains("tile")) return;
    queuePreload();
    tile.classList.remove("is-ring-return");
    const from = e.detail && e.detail.from;
    const scope = nav.scope;
    if (!from || !from.isConnected || el.contains(from) || !scope || !scope.el.contains(from)) return;
    const a = tile.getBoundingClientRect();
    const b = from.getBoundingClientRect();
    if (b.bottom <= a.top + RETURN_PAD || b.top >= a.bottom - RETURN_PAD) tile.classList.add("is-ring-return");
  });
  el.addEventListener("nav-blur", (e) => { if (e.target.classList) e.target.classList.remove("is-ring-return"); });

  // Game tiles without text and without marks above (07 2.2): the source mark stands next to the
  // title of the focus tile, "not available" shows the dimmed tile (art.js sets is-dim)
  function build(entry) {
    const node = h("div.tile", { dataset: { id: entry.id } }, artBox(entry), h("span.tile-run"), h("div.progress.tile-prog", h("i")));
    node.addEventListener("press", (e) => { if (handlers.onPress) handlers.onPress(node.entry, e); });
    return node;
  }

  // Syncs a tile with the state of its entry (image only if the address changed)
  function refresh(node, entry) {
    node.entry = entry;
    updateArt(node.querySelector(".art"), entry);
    node.classList.toggle("is-running", !!entry.running);
    updateInstall(node);
  }

  // Jogo instalando (Aurelia): barrinha embaixo do bloco
  function updateInstall(node) {
    const job = installJobFor(node.entry);
    node.classList.toggle("is-installing", !!job);
    const fill = node.querySelector(".tile-prog > i");
    if (fill) fill.style.setProperty("--p", String(job ? installPercent(job) / 100 : 0));
  }
  let seenConnected = false;
  const unsubInstall = store.subscribe(["store_jobs"], () => {
    if (el.isConnected) seenConnected = true;
    else if (seenConnected) { unsubInstall(); return; }
    tiles.forEach(updateInstall);
  });

  function layout() {
    tiles.forEach((node, i) => {
      const d = i - index;
      node.style.setProperty("--d", d);
      node.classList.toggle("is-before", d < 0);
      node.classList.toggle("is-current", d === 0);
      // Only the focus tile is a target of focus control; Left/Right shifts the row
      if (d === 0) { node.setAttribute("data-focus", ""); node.setAttribute("data-focus-default", ""); }
      else { node.removeAttribute("data-focus"); node.removeAttribute("data-focus-default"); }
      node.classList.toggle("is-running", !!entries[i].running);
    });
  }

  // Sets the entries. opts.first: position of the entry the focus stands on as long as the
  // user has not moved the row. opts.last: last position the focus falls back to
  // when its entry has vanished (so that it does not land on a system tile at the end).
  function setEntries(next, opts = {}) {
    const hadFocus = nav.current && el.contains(nav.current);
    const wanted = entries[index] && entries[index].id;
    const before = index;
    entries = next || [];
    const max = Math.max(0, entries.length - 1);
    const found = entries.findIndex((e) => e.id === wanted);
    if (!touched) index = Math.min(opts.first || 0, max);
    else if (found >= 0) index = found;
    else index = Math.min(before, opts.last === undefined ? max : Math.max(0, Math.min(opts.last, max)));
    const same = entries.length === tiles.length && entries.every((e, i) => tiles[i].dataset.id === e.id);
    tiles = entries.map((entry) => {
      let node = nodes.get(entry.id);
      if (!node) { node = build(entry); nodes.set(entry.id, node); }
      refresh(node, entry);
      return node;
    });
    for (const [id, node] of [...nodes]) if (!tiles.includes(node)) nodes.delete(id);
    if (!same) {
      el.classList.add("is-still");            // new tiles should not glide into their place
      el.replaceChildren(...tiles);
      layout();
      void el.offsetWidth;
      el.classList.remove("is-still");
    } else {
      layout();
    }
    if (hadFocus) focusCurrent();
    queuePreload();
    return same;
  }

  // Swaps only images and marks of the named entries (lib.changed with reason "art").
  // Returns the entries that stand in this row.
  function patch(list) {
    const hit = [];
    for (const entry of list || []) {
      const i = entries.findIndex((e) => e.id === entry.id);
      if (i < 0) continue;
      entries[i] = { ...entry, running: entries[i].running };
      refresh(tiles[i], entries[i]);
      hit.push(entries[i]);
    }
    return hit;
  }

  function focusCurrent() {
    return tiles[index] ? nav.focus(tiles[index]) : false;
  }

  // Moves the focus by delta entries. Returns false at the edge.
  function move(delta, repeat = false) {
    const next = Math.max(0, Math.min(entries.length - 1, index + delta));
    // At the edge: brief bump, when held only once (sound.js)
    if (next === index) { sound.play("edge", { repeat }); return false; }
    const hadFocus = nav.current && el.contains(nav.current);
    index = next;
    touched = true;
    el.classList.toggle("is-fast", !!repeat);
    layout();
    if (hadFocus) nav.focus(tiles[index], { repeat });
    sound.play("focus", { repeat });
    if (handlers.onChange) handlers.onChange(entries[index], index, { repeat });
    queuePreload();
    return true;
  }

  // Move tile (E69): swaps the focus tile with its neighbour; the focus moves along.
  // lo/hi: limits (positions) beyond which it must not go (system tiles at the edge)
  function shift(delta, lo = 0, hi = entries.length - 1, repeat = false) {
    const next = index + delta;
    if (next < lo || next > hi || next < 0 || next >= entries.length) { sound.play("edge", { repeat }); return false; }
    [entries[index], entries[next]] = [entries[next], entries[index]];
    [tiles[index], tiles[next]] = [tiles[next], tiles[index]];
    index = next;
    touched = true;
    layout();
    nav.focus(tiles[index], { repeat });
    sound.play("focus", { repeat });
    return true;
  }

  function setMoving(on) {
    for (const node of tiles) node.classList.remove("is-moving");
    if (on && tiles[index]) tiles[index].classList.add("is-moving");
    el.classList.toggle("is-moving", !!on);
  }

  function select(id) {
    const found = entries.findIndex((e) => e.id === id);
    if (found < 0 || found === index) return found >= 0;
    index = found;
    touched = true;
    layout();
    queuePreload();
    return true;
  }

  function setRunning(ids) {
    for (const e of entries) e.running = ids.has(e.id);
    tiles.forEach((node, i) => refresh(node, entries[i]));
    layout();
  }

  return {
    el, setEntries, patch, move, shift, setMoving, select, focusCurrent, setRunning,
    get entries() { return entries; },
    get index() { return index; },
    get current() { return entries[index] || null; },
    get currentTile() { return tiles[index] || null; },
    get touched() { return touched; },
  };
}
