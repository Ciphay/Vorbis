// Store (blueprint E68): find, buy and install games from the Steam shop, without seeing a store app.
// Tabs on top (the shop's lists and search); grid of landscape tiles with price, discount and badge (in your library,
// installed, loading). L1/R1 tabs, Cross opens the page of the
// game, Triangle searches, Options picks the genre (E70). The lists come page by page (store.list)
// and load more while scrolling. Login happens in the Vorbis OS browser (button top right).
// Tiles stay in place on reloads and new badges (only new ones are added), images load
// lazily around the visible area (E99). If a page does not arrive, “Try again” appears at the end.
import { h, icon, gridTop } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { S, fmt } from "../core/strings.js";
import { toast } from "../components/toast.js";
import { openMenu } from "../components/menu.js";
import { askText } from "../components/osk-input.js";
import { openStoreUrl, storeLogin, STORE_NAMES } from "./store-item.js";

const COLS = 4;
const ROWS_SHOWN = 3;             // two full rows and the start of the third
const ROWS_AHEAD = 2;             // this many rows behind (and one before) already get their image
const STORES = ["steam"];
// “My games” first (E69: what belongs to you, to install); opened with the second tab
const TABS = { steam: ["owned", "specials", "top_sellers", "new_releases", "coming_soon", "search"] };
const TAB_LABELS = {};               // labels supplied by the core
const TAB_TEXT = { ...S.stTabs };
const LOGIN_HINTS = { steam: "stLoginHint" };
// The most recently chosen shop applies until Home restarts
const prefs = { store: "steam" };

// Tile of a game (also for other screens). lazy: the image only arrives with revealCard.
export function storeCard(c, { lazy = false, arriving = false } = {}) {
  const node = h("div.st-card" + (arriving ? ".is-arriving" : ""), { "data-focus": true, dataset: { id: c.id } });
  const img = h("img.st-pic", { alt: "", decoding: "async" });
  img.addEventListener("error", () => { if (img.getAttribute("src")) node.classList.add("is-noimg"); });
  img.addEventListener("load", () => { node.classList.remove("is-noimg"); node.classList.add("has-pic"); });
  node.append(h("div.st-img", img, h("span.st-ph")), h("span.st-flag", { hidden: true }), h("div.st-name.ell"), h("div.st-price-row"));
  paintCard(node, c, lazy);
  return node;
}

// New state of the same tile (badge, price): the node stays, the image only on a new address
function paintCard(node, c, lazy = false) {
  const old = node.card;
  node.card = c;
  if (!old || old.image !== c.image) {
    const lazyNow = lazy && !node.querySelector(".st-img > img.st-pic").getAttribute("src");
    node.classList.toggle("is-noimg", !c.image);
    node.classList.remove("has-pic");
    for (const img of node.querySelectorAll(".st-img > img")) {
      if (!c.image) { img.removeAttribute("src"); delete img.dataset.src; }
      else if (lazyNow) img.dataset.src = c.image;
      else { delete img.dataset.src; img.src = c.image; }
    }
  }
  if (!old || old.title !== c.title) {
    node.querySelector(".st-ph").textContent = c.title;
    node.querySelector(".st-name").textContent = c.title;
  }
  const kind = c.installed ? "installed" : c.downloading ? "loading" : c.owned ? "owned" : "";
  const flag = node.querySelector(".st-flag");
  flag.hidden = !kind;
  flag.textContent = kind === "installed" ? S.stInstalled : kind === "loading" ? S.stDownloading : kind ? S.stOwned : "";
  if (kind) flag.dataset.kind = kind; else delete flag.dataset.kind;
  node.querySelector(".st-price-row").replaceChildren(...(c.discount
    ? [h("span.st-disc", { text: "−" + fmt(S.dlPercent, { n: c.discount }) }), h("span.st-old", { text: c.original }), h("span.st-price", { text: c.price })]
    : [h("span.st-price", { text: c.price })]));
}

function revealCard(node) {
  for (const img of node ? node.querySelectorAll(".st-img > img[data-src]") : []) { img.src = img.dataset.src; delete img.dataset.src; }
}

function create(params = {}) {
  const state = { store: params.store || prefs.store, tab: "", genre: "", genres: [], sections: {}, lists: new Map(),
    query: "", top: 0, loggedIn: false, failed: "", wantGrid: false };
  state.tab = params.tab || TABS[state.store][1];
  const tabs = h("div.lib-tabs", { "data-focus-group": true });
  let tabEls = [];
  // Label in its own box: the focus ring extends beyond the tab
  function buildTabs() {
    tabEls = TABS[state.store].map((id) => h("div.lib-tab", { "data-focus": true, dataset: { tab: id } }, h("span", { text: TAB_TEXT[id] || TAB_LABELS[id] || id })));
    tabs.replaceChildren(...tabEls);
  }
  buildTabs();
  const storeEls = STORES.map((id) => h("div.st-store", { "data-focus": true, dataset: { store: id }, text: STORE_NAMES[id] }));
  const storeBox = h("div.st-stores", { "data-focus-group": true, hidden: STORES.length < 2 }, storeEls);
  const genreBtn = h("div.btn.is-secondary.st-genre", { "data-focus": true, "data-nav-down": ".st-card[data-focus-default]" },
    icon("sort"), h("span.btn-label", { text: S.stGenreShort }));
  const account = h("div.btn.is-secondary.st-account", { "data-focus": true, "data-nav-down": ".st-card[data-focus-default]" },
    icon("user"), h("span.btn-label", { text: S.stLogin }));
  const headBtns = h("div.st-head-btns", { "data-focus-group": true }, genreBtn, account);
  // Shops and buttons in one row: with seven shops (E100) the genre is shortened, so that
  // buttons and shops do not overlap
  const headRow = h("div.st-top", storeBox, headBtns);
  const count = h("span.lib-count.ell");
  // data-scroll: the right stick scrolls the grid row by row (core/nav.js, E99)
  const grid = h("div.st-grid", { "data-scroll": true });
  let nodes = new Map();          // shop:ID -> tile of the shown list
  // At the end of a list whose next page did not arrive: Cross asks again (E99)
  const retryWhy = h("div.st-retry-why.ell");
  const retryCard = h("div.st-card.st-retry", { "data-focus": true },
    h("div.st-img", icon("restart")), h("div.st-name.ell", { text: S.retry }), retryWhy);
  // The card has no ID; if focus is on it, render and fetchPage remember that
  const RETRY = Symbol("retry");
  // Skeleton: empty cards that pulse in place of the text "Carregando a loja …" until the content arrives (outside the grid:
  // does not take part in navigation)
  const skel = h("div.st-skel", { "aria-hidden": "true" }, Array.from({ length: COLS * 3 }, (_, i) =>
    h("div.st-card.st-skel-card", { style: "--st-skel-delay:" + (i % COLS) * 90 + "ms" }, h("div.st-img"), h("div.st-skel-line"), h("div.st-skel-line.is-short"))));
  const view = h("div.st-view", { "data-focus-group": true }, skel, grid);
  const empty = h("div.lib-empty", { hidden: true });
  const el = h("div.library.store",
    h("div.lib-icon", icon("store")),
    h("div.lib-title", { text: S.stTitle }), headRow,
    tabs,
    h("div.lib-head", count),
    view, empty);
  let serial = 0;
  let jobIds = "";                // which downloads are running (only a change reloads the badges)

  // Lists (E70): own pages per tab, genre and search term, loaded more while scrolling
  function listKey(tab = state.tab) { return [state.store, tab, state.genre, tab === "search" ? state.query : ""].join("|"); }
  function list(tab = state.tab) {
    const key = listKey(tab);
    if (!state.lists.has(key)) state.lists.set(key, { items: [], page: -1, more: true, total: 0, loading: false, failed: "" });
    return state.lists.get(key);
  }

  function cards() {
    if (state.tab === "owned") return (state.sections.owned || {}).items || [];
    return list().items;
  }

  function genreLabel() {
    const g = state.genres.find((x) => x.id === state.genre);
    return g ? g.label : "";
  }

  // Only change what is different: if the first tiles stay the same (loading more, new badges), they
  // stay in the document, and the focus ring does not flash anew (E99)
  function syncGrid(all) {
    const now = grid.children;
    let i = 0;
    while (i < now.length && i < all.length && now[i] === all[i]) i += 1;
    while (now.length > i) now[now.length - 1].remove();
    grid.append(...all.slice(i));
  }

  function render(keepId) {
    const items = cards();
    const fresh = new Map();
    const arriving = [];
    const cardNodes = items.map((c) => {
      const id = state.store + ":" + c.id;
      let node = nodes.get(id);
      if (node) paintCard(node, c, true);
      else { node = storeCard(c, { lazy: true, arriving: true }); arriving.push(node); }
      fresh.set(id, node);
      return node;
    });
    nodes = fresh;
    const l = state.tab === "owned" ? null : list();
    // The card also stays during the retry ("Lädt …"): if it dropped out on a new
    // state, focus would jump to the start of the list (E99)
    const failed = l ? l.failed : "";
    const busy = !!(failed && l.loading);
    retryCard.classList.toggle("is-busy", busy);
    retryWhy.textContent = busy ? "" : failed;
    const all = failed ? [...cardNodes, retryCard] : cardNodes;
    const retryAt = [...grid.children].indexOf(retryCard);
    syncGrid(all);
    arriving.forEach((n, i) => n.style.setProperty("--st-delay", Math.min(i, 12) * 30 + "ms"));      // staggered entrance
    if (arriving.length) requestAnimationFrame(() => arriving.forEach((n) => n.classList.remove("is-arriving")));
    for (const c of grid.querySelectorAll("[data-focus-default]")) c.removeAttribute("data-focus-default");
    all.forEach((n, i) => { if (i < COLS) n.setAttribute("data-nav-up", ".lib-tab.is-active"); else n.removeAttribute("data-nav-up"); });
    // Focus on the card: itself while the page is missing; once it arrived, the card's place (the first new tile)
    const keep = (keepId === RETRY ? (failed ? retryCard : cardNodes[retryAt] || cardNodes[cardNodes.length - 1])
      : all.find((n) => n.dataset.id === keepId)) || all[0];
    if (keep) keep.setAttribute("data-focus-default", "");
    for (const t of tabEls) {
      t.classList.toggle("is-active", t.dataset.tab === state.tab);
      if (all.length) t.setAttribute("data-nav-down", ".st-card[data-focus-default]"); else t.removeAttribute("data-nav-down");
      t.setAttribute("data-nav-up", ".st-store.is-active");
    }
    const name = STORE_NAMES[state.store];
    account.querySelector(".btn-label").textContent = state.loggedIn ? S.stLoggedInShort : S.stLoginShort;
    account.dataset.store = name;
    account.classList.toggle("is-in", state.loggedIn);
    genreBtn.querySelector(".btn-label").textContent = state.genre ? genreLabel() : S.stGenreShort;
    genreBtn.classList.toggle("is-in", !state.genre);
    genreBtn.hidden = state.tab === "owned" || !state.genres.length;
    for (const b of storeEls) b.classList.toggle("is-active", b.dataset.store === state.store);
    const parts = [];
    if (state.tab === "search" && state.query) parts.push(fmt(S.libQuery, { q: state.query }));
    if (state.genre && state.tab !== "owned") parts.push(genreLabel());
    const total = l ? l.total : items.length;
    if (total) parts.push(fmt(S.stCount, { n: total.toLocaleString(S.locale) }));
    count.textContent = parts.join(" · ");
    empty.textContent = (state.failed && state.tab !== "owned" ? state.failed : "")
      || (state.tab === "search" ? (state.query ? fmt(S.stSearchNone, { q: state.query }) : S.stSearchEmpty)
        : state.tab === "owned" ? (state.loggedIn ? S.stOwnedNone : S.stOwnedEmpty)
          : l && !l.loading && l.page >= 0 ? S.stListEmpty : "");
    empty.hidden = all.length > 0 || !empty.textContent;
    skel.classList.toggle("is-on", all.length === 0 && !empty.textContent && state.tab !== "owned");
    scrollTo(keep);
    return keep;
  }

  function scrollTo(node) {
    state.top = gridTop(node && grid.contains(node) ? [...grid.children].indexOf(node) : -1, COLS, state.top);
    grid.style.setProperty("--top", state.top);
    reveal();
  }

  // Images only around the visible area: one row before, the visible ones and two behind
  function reveal() {
    const kids = grid.children;
    const last = Math.min(kids.length, (state.top + ROWS_SHOWN + ROWS_AHEAD) * COLS);
    for (let i = Math.max(0, state.top - 1) * COLS; i < last; i += 1) revealCard(kids[i]);
  }

  // If another page lies on top (a game's page), onShow({back}) catches up the badges
  function isTop() { return !!(router.top && router.top.inst && router.top.inst.el === el); }

  function focusedId() {
    if (!nav.current || !grid.contains(nav.current)) return null;
    return nav.current === retryCard ? RETRY : nav.current.dataset.id;
  }

  // Next page of the current tab; focus stays on its tile.
  // After an error only an explicit retry (retry: card “Try again”,
  // Cross on the active tab) or a new state (load) asks again. Otherwise every movement in
  // the last rows triggered another call with a timeout (E99); before, nothing worked at all anymore.
  async function fetchPage(tab = state.tab, { retry = false } = {}) {
    if (tab === "owned" || (tab === "search" && !state.query)) return;
    const l = list(tab);
    if (l.loading || !l.more || (l.failed && !retry)) return;
    l.loading = true;
    const key = listKey(tab);
    if (retry) { retryCard.classList.add("is-busy"); retryWhy.textContent = ""; }
    let r;
    try {
      r = await call("store.list", { store: state.store, tab, page: l.page + 1, genre: state.genre, query: tab === "search" ? state.query : "" });
    } catch (e) { r = { ok: false, message: (e && e.message) || S.stFailed }; }
    l.loading = false;
    if (!r || r.ok === false) l.failed = (r && r.message) || S.stFailed;
    else {
      l.failed = "";
      const seen = new Set(l.items.map((c) => c.id));
      l.items.push(...(r.items || []).filter((c) => !seen.has(c.id)));
      l.page += 1;
      l.more = !!r.more;
      l.total = Number(r.total) || l.items.length;
    }
    if (listKey() !== key) return;            // meanwhile another tab, genre or shop
    const keep = focusedId();
    const node = render(keep);
    // Into the list if it was wanted (opening, L1/R1) and nobody has moved focus in the meantime.
    // From the retry, render gives the first new tile (or “Try again” again); if an empty list came, the tab
    if ((keep || state.wantGrid) && node) nav.focus(node);
    else if (keep === RETRY) nav.focus(tabEls.find((t) => t.dataset.tab === state.tab));
    if (node) state.wantGrid = false;
    nav.ensure();
  }

  // Badges (yours, installed, loading) anew: fetch loaded pages again (the core
  // has them in its cache)
  async function refreshMarks() {
    const l = state.tab === "owned" ? null : list();
    if (!l || l.page < 0 || l.web) return;
    const pages = l.page + 1;
    const fresh = [];
    for (let p = 0; p < pages; p += 1) {
      try {
        const r = await call("store.list", { store: state.store, tab: state.tab, page: p, genre: state.genre, query: state.tab === "search" ? state.query : "" });
        fresh.push(...((r && r.items) || []));
      } catch (e) { return; }
    }
    const byId = new Map(fresh.map((c) => [c.id, c]));
    l.items = l.items.map((c) => byId.get(c.id) || c);
    const keep = focusedId();
    const node = render(keep);
    if (keep && node) nav.focus(node);
  }

  async function load({ focusGrid = false, keepId = null, marks = false } = {}) {
    const mine = ++serial;
    state.failed = "";
    const requestedTab = state.tab;
    const requestedList = requestedTab === "owned" ? null : list(requestedTab);
    if (requestedList && requestedList.page < 0) fetchPage(requestedTab);
    try {
      const r = await call("store.front", { store: state.store });
      if (mine !== serial) return;
      if (!r || r.ok === false) state.failed = (r && r.message) || S.stFailed;
      state.sections = {};
      for (const sec of (r && r.sections) || []) state.sections[sec.id] = sec;
      state.loggedIn = !!(r && r.loggedIn);
      state.genres = (r && r.genres) || [];
      // Tabs from the core (E94): “My games” first, search at the end, the lists of the shop in between
      if (r && Array.isArray(r.tabs) && r.tabs.length) {
        for (const [id, label] of r.tabs) TAB_LABELS[id] = label;
        const want = ["owned", ...r.tabs.map((t) => t[0]).filter((id) => id !== "owned" && id !== "search"), "search"];
        if (want.join() !== TABS[state.store].join()) {
          TABS[state.store] = want;
          if (!want.includes(state.tab)) state.tab = want[1];
          buildTabs();
        }
      }
    } catch (e) {
      if (mine !== serial) return;
      state.failed = (e && e.message) || S.stFailed;
    }
    const l = state.tab === "owned" ? null : list();
    const inGrid = nav.current && grid.contains(nav.current);
    const keep = render(keepId || focusedId());
    if ((focusGrid || inGrid) && keep) nav.focus(keep);
    else if (focusGrid) state.wantGrid = true;
    nav.ensure();
    // A new state is also a reason to fetch a failed page again (E99). The
    // “Try again” card stays in place and with it the focus; before, it dropped out, the
    // focus jumped to the start, and the missing page was only fetched by the next scroll to the end.
    if (l && l.failed) fetchPage(state.tab, { retry: true });
    // Without a loaded page fetch the first; badges only need to be refreshed on loaded pages
    else if (l && l.page < 0) fetchPage();
    if (marks && l && l.page >= 0) refreshMarks();
  }

  async function search() {
    let text;
    try { text = await askText({ title: S.stSearchTitle, initial: state.query }); } catch (e) { return; }
    if (text === null || !text.trim()) return;
    state.query = text.trim();
    if (state.tab !== "search") setTab("search", false, false);
    render(null);
    // The result gets focus as soon as it is there: if setTab has already requested the first page,
    // the call below returns immediately (page still loading), and only this first fetch focuses
    // (before, focus then stayed on the tab “Search”)
    state.wantGrid = true;
    // retry: the same term after an error asks anew (without an error it makes no difference)
    await fetchPage("search", { retry: true });
    const first = grid.firstElementChild;
    if (first) nav.focus(first); else nav.focus(tabEls.find((t) => t.dataset.tab === "search"));
  }

  // Store or tab switch: the old content fades out, then the new one comes in (cards with fade)
  let swapTimer = 0;
  function swapped(fn) {
    clearTimeout(swapTimer);
    grid.classList.add("is-swapping");
    swapTimer = setTimeout(() => { fn(); grid.classList.remove("is-swapping"); }, 160);
  }

  function setTab(id, focusGrid, ask = true) {
    if (id === state.tab) {
      // Cross on the active tab of a list whose page did not arrive: ask again (E99)
      const l = id === "owned" ? null : list();
      if (l && l.failed) fetchPage(id, { retry: true });
      return;
    }
    state.tab = id;
    sound.play("tab");
    const active = tabEls.find((t) => t.dataset.tab === id);
    if (nav.current && tabs.contains(nav.current) && active) nav.focus(active);
    swapped(() => {
      if (state.tab !== id) return;
      const keep = render(null);
      if (focusGrid && keep) nav.focus(keep);
      else if (focusGrid) { nav.focus(active); state.wantGrid = true; }
      if (id === "search" && !state.query && ask) { search(); return; }
      if (list().page < 0) fetchPage();
    });
  }

  async function chooseGenre() {
    if (state.tab === "owned") return;
    const items = [{ id: "all", label: S.stGenreAll, icon: state.genre ? "none" : "check" },
      ...state.genres.map((g) => ({ id: g.id, label: g.label, icon: g.id === state.genre ? "check" : "none" }))];
    const choice = await openMenu(items, { cls: "menu-center", title: S.stGenre, initial: state.genre || "all" });
    if (!choice) return;
    const genre = choice === "all" ? "" : choice;
    if (genre === state.genre) return;
    state.genre = genre;
    state.wantGrid = true;
    const keep = render(null);
    nav.focus(keep || genreBtn);
    if (list().page < 0) await fetchPage();
  }

  async function login() {
    const r = await openStoreUrl("store.login", { store: state.store });
    if (r && r.ok) toast({ title: fmt(S.stLoginStore, { store: STORE_NAMES[state.store] }),
      body: fmt(S[LOGIN_HINTS[state.store]], { store: STORE_NAMES[state.store] }), icon: "info" });
  }

  function setStore(id) {
    if (id === state.store) return;
    state.store = prefs.store = id;
    state.tab = TABS[id][1];
    state.sections = {};
    state.query = "";
    state.genre = "";
    state.loggedIn = false;
    sound.play("tab");
    buildTabs();
    const focusGrid = !(nav.current && storeBox.contains(nav.current));
    swapped(() => { if (state.store !== id) return; render(null); load({ focusGrid }); });
  }

  account.addEventListener("press", () => { if (!state.loggedIn) login(); else load({ marks: true }); });
  genreBtn.addEventListener("press", chooseGenre);
  tabs.addEventListener("press", (e) => {
    const t = e.target.closest(".lib-tab");
    if (!t) return;
    if (t.dataset.tab === "search" && state.tab === "search") search(); else setTab(t.dataset.tab, false);
  });
  grid.addEventListener("nav-focus", (e) => {
    for (const c of grid.querySelectorAll("[data-focus-default]")) c.removeAttribute("data-focus-default");
    e.target.setAttribute("data-focus-default", "");
    scrollTo(e.target);
    // Shortly before the end of the loaded games fetch the next page
    const at = [...grid.children].indexOf(e.target);
    if (at >= grid.children.length - 3 * COLS) fetchPage();
  });
  // If someone moves focus themselves, it no longer jumps into the loaded list
  el.addEventListener("nav-move", () => { state.wantGrid = false; });
  grid.addEventListener("press", (e) => {
    const node = e.target.closest(".st-card");
    if (node && node.card) router.go("store-item", { store: state.store, id: node.card.id, card: node.card });
  });
  retryCard.addEventListener("press", () => fetchPage(state.tab, { retry: true }));

  storeBox.addEventListener("press", (e) => { const b = e.target.closest(".st-store"); if (b) setStore(b.dataset.store); });

  function onPad(button, ev) {
    if (ev.repeat) return false;
    const tabsList = TABS[state.store];
    const index = tabsList.indexOf(state.tab);
    switch (button) {
      case "l1": if (index > 0) setTab(tabsList[index - 1], true); else sound.play("edge"); return true;
      case "r1": if (index < tabsList.length - 1) setTab(tabsList[index + 1], true); else sound.play("edge"); return true;
      case "l2": case "r2": {
        const at = STORES.indexOf(state.store) + (button === "r2" ? 1 : -1);
        if (at >= 0 && at < STORES.length) setStore(STORES[at]); else sound.play("edge");
        return true;
      }
      case "triangle": search(); return true;
      case "square": setStore(STORES[(STORES.indexOf(state.store) + 1) % STORES.length]); return true;
      case "options": chooseGenre(); return true;
      default: return false;
    }
  }

  function onEvent(event, payload) {
    // New state (download finished, purchase, login): refresh the badges on the tiles. Back
    // from the browser (login, purchase: nothing in front anymore) likewise means ask again.
    // New images of the library (reason "art", after an installation every 1–2 s) change no badge.
    // Only while the store is on top: below it (a game's page) onShow({back}) catches up,
    // instead of re-asking all loaded pages on every return to Home (E99)
    let fresh = (event === "lib.changed" && !(payload && payload.reason === "art")) || event === "store.owned"
      || (event === "state" && payload && "foreground" in payload && !payload.foreground);
    if (event === "state" && payload && Array.isArray(payload.store_jobs)) {
      // Proton jobs (E101/E102) are in the same list but change no badge in the store
      const ids = payload.store_jobs.filter((j) => j.store !== "proton").map((j) => j.id).join(",");
      if (ids !== jobIds) { jobIds = ids; fresh = true; }
    }
    if (fresh && isTop()) load({ marks: true });
  }

  load({ focusGrid: true });
  return {
    el, onPad, onEvent,
    // Back from the browser (login, purchase): ask again what belongs to you
    onShow(info) { nav.ensure(); if (info && info.back) load({ marks: true }); },
  };
}

export default { id: "store", create };
