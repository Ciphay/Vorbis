// Widget bar at the bottom of Home (E126): cards below the hub, reachable with the controller (Down all the way to the bottom).
//   Storage space      free/total on the games disk (widgets.get)           Cross: “Free up space”
//   Trophies           sums per tier from all Steam games (E124)            Cross: overview “Trophies”
//   Wishlist           deals from <state>/wishlist-deals.json (E122)        Cross: the store (Steam)
//   Recently played    the latest games of the row (without core)           Cross on a game: start or bring to front
// Each widget individually under Settings > Home screen > Widgets (sys.state.widgets). A section of the hub
// with always (hub-sections.js), so only in Home, for every entry. Performance rules of Home: nothing moves on
// its own, loading happens only when the hub is open, and at most every REFRESH_MS (never while Home is covered).
import { h, icon, sizeText } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { store } from "../core/store.js";
import { S, fmt, whenText } from "../core/strings.js";
import { artBox } from "./art.js";
import { activateEntry } from "./entry-actions.js";
import { ensureTrophyStyle, openTrophies, tierCounts, trophySummary } from "./trophies.js";

const REFRESH_MS = 5 * 60 * 1000;
const RECENT = 3;
const KINDS = ["storage", "trophies", "deals", "recent"];

// recent(): entries of the game row of Home (most recently played first)
export function createWidgetBar({ recent = () => [] } = {}) {
  ensureTrophyStyle();
  const cards = {
    storage: h("div.wg.wg-storage", { "data-focus": true, dataset: { kind: "storage" } }),
    trophies: h("div.wg.wg-trophies", { "data-focus": true, dataset: { kind: "trophies" } }),
    deals: h("div.wg.wg-deals", { "data-focus": true, dataset: { kind: "deals" } }),
    recent: h("div.wg.wg-recent", { dataset: { kind: "recent" } }),
  };
  const bar = h("div.wg-bar", KINDS.map((k) => cards[k]));
  const el = h("div.hub-sec.hub-widgets", { hidden: true }, h("div.hub-sec-title", { text: S.wgTitle }), bar);
  let loadedAt = 0;
  let loading = null;
  let data = { storage: null, deals: null, trophies: null };
  let painted = false;

  const on = () => ({ storage: true, trophies: true, deals: true, recent: true, ...(store.state.widgets || {}) });

  function head(sym, label) {
    return h("div.wg-head", icon(sym), h("span.ell", { text: label }));
  }

  function paintStorage() {
    const d = data.storage;
    const used = d && d.total ? 1 - d.free / d.total : 0;
    cards.storage.replaceChildren(head("storage", S.wgStorage),
      h("div.wg-value.ell", { text: d ? fmt(S.wgStorageFree, { free: sizeText(d.free) }) : S.wgStorageNone }),
      h("div.wg-sub.ell", { text: d ? fmt(S.wgStorageOf, { total: sizeText(d.total), name: d.label || "" }) : "" }),
      h("div.wg-line", h("i", { style: { "--p": String(Math.max(0, Math.min(1, used))) } })));
  }

  function paintTrophies() {
    const r = data.trophies;
    const t = r && r.ok && r.totals;
    cards.trophies.replaceChildren(head("trophy", S.wgTrophies),
      h("div.wg-value.ell", { text: t && t.unlocked ? Number(t.unlocked).toLocaleString(S.locale) : S.wgTrophiesNone }),
      t && t.unlocked ? tierCounts(t, { cls: "wg-tiers" }) : h("div.wg-sub.ell", { text: S.wgTrophiesHint }));
  }

  function paintDeals() {
    const d = data.deals;
    let value = S.wgDealsNever;
    let sub = S.wgDealsLogin;
    if (d) {
      value = d.count === 1 ? S.wgDealsOne : d.count ? fmt(S.wgDealsCount, { n: d.count }) : S.wgDealsZero;
      sub = [d.count ? fmt(S.wgDealsBest, { n: d.best }) : "", d.checked ? fmt(S.wgDealsChecked, { when: whenText(d.checked) }) : ""]
        .filter(Boolean).join(" · ");
    }
    cards.deals.replaceChildren(head("store", S.wgDeals), h("div.wg-value.ell", { text: value }), h("div.wg-sub.ell", { text: sub }));
  }

  function paintRecent() {
    // If the focus was on a cover, it stays there (or on the first one): otherwise it vanished with the old element,
    // and the hub stayed shifted without nav-blur
    const held = nav.current && cards.recent.contains(nav.current) ? nav.current.dataset.id || "" : null;
    const list = recent().filter((e) => e && e.kind === "game" && !e.system && e.last_played).slice(0, RECENT);
    const covers = list.map((e) => {
      const node = h("div.wg-cover", { "data-focus": true, dataset: { id: e.id } }, artBox(e, { withTitle: false }));
      node.addEventListener("press", () => activateEntry(e));
      return node;
    });
    cards.recent.replaceChildren(head("clock", S.wgRecent),
      covers.length ? h("div.wg-covers", covers) : h("div.wg-sub.ell", { text: S.wgRecentNone }));
    if (held !== null) {
      const again = covers.find((n) => n.dataset.id === held) || covers[0];
      if (!(again && nav.focus(again))) [cards.deals, cards.trophies, cards.storage].some((c) => !c.hidden && nav.focus(c));
    }
  }

  // Which widgets are visible; without any, the section stays hidden
  function apply() {
    const want = on();
    for (const k of KINDS) cards[k].hidden = !want[k];
    el.hidden = !painted || !KINDS.some((k) => want[k]);
  }

  function paint() {
    paintStorage();
    paintTrophies();
    paintDeals();
    paintRecent();
    painted = true;
    apply();
  }

  async function fetchAll() {
    const want = on();
    const [w, t] = await Promise.all([
      want.storage || want.deals ? call("widgets.get").catch(() => null) : null,
      want.trophies ? trophySummary() : null,
    ]);
    data = { storage: w ? w.storage : null, deals: w ? w.deals : null, trophies: t };
    loadedAt = Date.now();
  }

  // Hub open: ask anew at most every REFRESH_MS; “Last played” comes from the row and is always fresh
  async function load() {
    if (!store.visible) { if (painted) paintRecent(); return; }
    if (Date.now() - loadedAt > REFRESH_MS) {
      if (!loading) loading = fetchAll().finally(() => { loading = null; });
      await loading;
    }
    paint();
  }

  cards.storage.addEventListener("press", () => router.go("cleanup"));
  cards.trophies.addEventListener("press", () => openTrophies());
  cards.deals.addEventListener("press", () => router.go("store", { store: "steam" }));

  return {
    section: { el, always: true, setEntry() {}, load },
    apply,
    // New trophies or another widget on: ask fresh at the next opening
    invalidate() { loadedAt = 0; },
    get el() { return el; },
  };
}
