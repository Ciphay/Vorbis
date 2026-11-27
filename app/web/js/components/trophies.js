// Steam trophies (E124): data from the core (trophies.game, trophies.summary, trophies.icons), briefly cached, the
// building blocks (trophy per tier, rarity, progress) and the "Trophies" section below the hub (hub-sections.js).
// Only Steam games (steam:<appid>) have trophies; everything else does not even ask and shows nothing.
// Tiers by rarity (the core's own definition): under 10 % gold, under 35 % silver, otherwise bronze; all of a
// game's trophies = platinum. The trophies are own symbols (icons.svg trophy, trophy-<tier>).
// Screens "trophies" (overview) and "trophies-game" (list of one game) live in screens/trophies.js;
// openTrophies() registers them with the router itself the first time.
import { h, icon, ensureStyle } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { router } from "../core/router.js";
import { S, fmt, whenText } from "../core/strings.js";
import { memoCall } from "./gameinfo.js";

// The core re-reads the files on every request if they changed; here only just long enough that card and
// section of the same entry (and home/game page alternating) do not ask twice
const KEEP_MS = 60 * 1000;
const KEEP_FAIL_MS = 15 * 1000;
const MAX = 30;
const memo = new Map();            // "<methode> <id>" -> {at, keep, promise}
export const TIERS = ["platinum", "gold", "silver", "bronze"];
const SHOWN = 6;                   // this many trophies the hub section shows

export function hasTrophies(entry) {
  return !!(entry && !entry.system && /^steam:\d+$/.test(String(entry.id || "")));
}

function ask(method, id) {
  return memoCall(memo, method + " " + (id || ""), method, id ? { id } : {}, { keep: KEEP_MS, keepFail: KEEP_FAIL_MS, max: MAX });
}

export const trophyGame = (id) => ask("trophies.game", id);
export const trophySummary = () => ask("trophies.summary", "");

// New trophies reported (event trophies.changed): ask fresh next time
export function forgetTrophies(id) {
  memo.delete("trophies.game " + (id || ""));
  memo.delete("trophies.summary ");
}

// Icons of the named trophies; the core loads missing ones from Steam (at most 24 per call)
export async function trophyIcons(id, keys) {
  if (!keys.length) return {};
  try {
    const r = await call("trophies.icons", { id, keys: keys.slice(0, 24) });
    return (r && r.icons) || {};
  } catch (e) {
    return {};
  }
}

// ---------------------------------------------------------------- Bausteine
export function ensureTrophyStyle() {
  ensureStyle("trophies");
}

export function tierIcon(tier) {
  return icon(TIERS.includes(tier) ? "trophy-" + tier : "trophy", "tr-tier" + (tier ? " is-" + tier : " is-none"));
}

function number(value, digits) {
  return Number(value).toLocaleString(S.locale, { maximumFractionDigits: digits, minimumFractionDigits: 0 });
}

export function rarityText(p) {
  return typeof p === "number" ? fmt(S.trRarity, { p: number(p, p < 1 ? 2 : 1) }) : "";
}

export function percentText(p) {
  return fmt(S.trPercent, { p: number(p || 0, 0) });
}

// Count per tier ("Trophy 2 · Trophy 23"); all: also tiers without a trophy (overview)
export function tierCounts(tiers, { all = false, cls = "" } = {}) {
  const t = tiers || {};
  const parts = TIERS.filter((k) => all || t[k]).map((k) =>
    h("span.tr-count", { dataset: { tier: k } }, tierIcon(k), h("b", { text: number(t[k] || 0, 0) })));
  return h("div.tr-counts" + (cls ? "." + cls : ""), parts);
}

export function progressBar(percent, cls = "") {
  const p = Math.max(0, Math.min(100, Number(percent) || 0));
  return h("div.tr-bar" + (cls ? "." + cls : ""), h("i", { style: { "--p": String(p / 100) } }));
}

// Name of a trophy; hidden, locked ones do not reveal it (the core does not send it then either)
export function trophyName(item) {
  return item.hidden ? S.trHidden : item.name || S.trHidden;
}
export function trophyDesc(item) {
  return item.hidden ? S.trHiddenDesc : item.desc || "";
}

// Area for the icon: image from Steam, otherwise a placeholder (trophy, or lock for hidden ones)
export function trophyArt(item) {
  const box = h("div.tr-art" + (item.unlocked ? "" : ".is-locked"));
  setTrophyArt(box, item);
  return box;
}
export function setTrophyArt(box, item) {
  if (item.icon) {
    const img = h("img", { alt: "", decoding: "async", src: item.icon });
    img.addEventListener("error", () => img.replaceWith(icon(item.hidden ? "lock" : "trophy")), { once: true });
    box.replaceChildren(img);
  } else {
    box.replaceChildren(icon(item.hidden ? "lock" : "trophy"));
  }
}

// Line below name and description: tier, rarity, date
export function trophyFoot(item) {
  const when = item.unlocked ? (item.time ? whenText(item.time) : S.trUnlockedNoDate) : "";
  return h("div.tr-foot", tierIcon(item.tier), h("span.ell", { text: [rarityText(item.rarity), when].filter(Boolean).join(" · ") }));
}

export async function ensureTrophyScreens() {
  if (router.known("trophies")) return;
  const m = await import("../screens/trophies.js");
  if (!router.known("trophies")) router.register(...m.screens);
}

// Overview without params; with {id, title?, entry?, focus?} directly the list of that game
export async function openTrophies(params = {}) {
  await ensureTrophyScreens();
  router.go(params.id ? "trophies-game" : "trophies", params);
}

// ---------------------------------------------------------------- Section "Trophies" below the hub
// Header with progress and tiers, the first six (most recently unlocked first, then locked), "All trophies".
// A cross on a trophy opens the game's list at that spot.
export function trophySection() {
  ensureTrophyStyle();
  const pct = h("div.tr-pct");
  const bar = progressBar(0, "tr-head-bar");
  const count = h("div.tr-head-count.ell");
  const counts = h("div.tr-head-tiers");
  const head = h("div.tr-head", pct, h("div.tr-head-main", bar, count), counts);
  const grid = h("div.tr-grid");
  const more = h("div.btn.is-secondary.tr-more", { "data-focus": true }, tierIcon(null), h("span.btn-label", { text: S.trAll }));
  const el = h("div.hub-sec.hub-trophies", { hidden: true }, h("div.hub-sec-title", { text: S.trTitle }), head, grid, more);
  let entry = null;
  let data = null;

  function card(item) {
    return h("div.tr-card" + (item.unlocked ? "" : ".is-locked"), { "data-focus": true, dataset: { key: item.key } },
      trophyArt(item),
      h("div.tr-card-text", h("div.tr-card-name.ell", { text: trophyName(item) }),
        h("div.tr-card-desc.clamp2", { text: trophyDesc(item) }), trophyFoot(item)));
  }

  function render(r) {
    data = r;
    const p = r.progress || {};
    pct.textContent = percentText(p.percent);
    bar.firstChild.style.setProperty("--p", String((p.percent || 0) / 100));
    count.textContent = fmt(S.trOfLong, { n: p.unlocked || 0, total: p.total || 0 });
    counts.replaceChildren(tierCounts(p.tiers, { all: true }));
    const items = ((r.steam && r.steam.items) || []).slice(0, SHOWN);
    grid.replaceChildren(...items.map(card));
    el.hidden = false;
    const missing = items.filter((i) => !i.icon && !i.hidden).map((i) => i.key);
    const want = entry && entry.id;
    if (missing.length) trophyIcons(want, missing).then((icons) => {
      if (!entry || entry.id !== want) return;
      for (const node of grid.children) {
        const url = icons[node.dataset.key];
        const item = items.find((i) => i.key === node.dataset.key);
        if (url && item) { item.icon = url; setTrophyArt(node.querySelector(".tr-art"), item); }
      }
    });
  }

  grid.addEventListener("press", (e) => {
    const t = e.target.closest(".tr-card");
    if (t && entry) openTrophies({ id: entry.id, title: entry.title, entry, focus: t.dataset.key });
  });
  more.addEventListener("press", () => { if (entry) openTrophies({ id: entry.id, title: entry.title, entry }); });

  return {
    el,
    setEntry(next) { entry = next; data = null; el.hidden = true; grid.replaceChildren(); },
    async load(target, current) {
      if (!hasTrophies(target)) { el.hidden = true; return; }
      const r = await trophyGame(target.id);
      if (!current()) return;
      if (r && r.ok && r.progress && r.progress.total) render(r); else el.hidden = true;
    },
    get data() { return data; },
  };
}
