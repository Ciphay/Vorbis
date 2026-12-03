import { h, icon, setIcon, after, cssMs } from "../core/dom.js";
import { call, notify } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { badge, marks } from "../components/art.js";
import { createTileRow } from "../components/tile-row.js";
import { createHub } from "../components/hub.js";
import { createStatusbar } from "../components/statusbar.js";
import { createBackdrop } from "../components/backdrop.js";
import { endingShown } from "../components/ending.js";
import { toast } from "../components/toast.js";
import { installJobFor } from "../components/install-progress.js";
import { activateEntry, openEntryMenu, openPowerMenu, isRunning, closeEntry, desktopMode, uiOpenedRecently } from "../components/entry-actions.js";
import { createWidgetBar } from "../components/widgets.js";
import { STEAM_LOGIN_ID, withSteamLoginTile } from "../components/steam-tile.js";
import { openSteamLogin } from "../components/steam-login.js";
import { ensureTrophyScreens, forgetTrophies } from "../components/trophies.js";

const JUMP = 5;
const AREAS = ["games", "apps", "media"];
const RETRY_MS = 2500;
const RETRIES = 6;
const RETRY_SLOW_MS = 30 * 1000;
const RETRY_SLOW_MAX_MS = 5 * 60 * 1000;
const CARDS_AGAIN_MS = 2 * 3600 * 1000;

const SYSTEM = { kind: "app", system: true, badge: "", art: {}, available: true, installed: true };
const LIBRARY_TILE = { ...SYSTEM, id: "sys:library", title: S.library, icon: "library", note: S.libraryHint, mainLabel: S.open };
const INSTALL_TILE = { ...SYSTEM, id: "sys:install", title: S.installTile, icon: "archive", note: S.installTileHint, mainLabel: S.installTileMain };
const FILES_TILE = { ...SYSTEM, id: "sys:files", title: S.exTitle, icon: "folder", note: S.exTileHint, mainLabel: S.open };
const STORE_TILE = { ...SYSTEM, id: "sys:store", title: S.stTitle, icon: "store", note: S.stTileHint, mainLabel: S.open };
const GALLERY_TILE = { ...SYSTEM, id: "sys:gallery", title: S.galTitle, icon: "image", note: S.galTileHint, mainLabel: S.open };

function installTile() {
  const jobs = store.state.jobs || [];
  const choice = jobs.find((j) => j.state === "needs-choice");
  const busy = jobs.find((j) => j.state === "running" || j.state === "finishing" || j.state === "installing" || j.state === "queued");
  const note = choice ? fmt(S.installTileChoice, { title: choice.title })
    : busy && busy.state === "installing" ? fmt(S.installTileInstalling, { title: busy.title })
    : busy ? fmt(S.installTileBusy, { title: busy.title, n: Math.round(Number(busy.percent) || 0) }) : S.installTileHint;
  return { ...INSTALL_TILE, note };
}

function create() {
  const state = { area: "games", hubOpen: false, loaded: false, shown: null, failed: 0, failCode: "", steamOut: false, lastLists: null,
    orders: { games: [], apps: [], media: [] }, hiddenTiles: new Set(), moving: null, focusPending: false };
  const rows = {};
  let labelTimer = null;
  let detailTimer = null;
  let retryTimer = null;
  let artTimer = null;
  let loadSerial = 0;
  const artIds = new Set();

  const tabLabels = { games: S.tabGames, apps: S.tabApps, media: S.tabMedia };
  const tabs = {};
  for (const area of AREAS) {
    tabs[area] = h("div.tab#tab-" + area, { "data-focus": true, "data-nav-down": "#row-current", "data-label": tabLabels[area], text: tabLabels[area] });
  }
  const head = h("div.home-head", { "data-focus-group": true }, ...AREAS.map((a) => tabs[a]));
  const power = h("div.status-power#status-power", { "data-focus": true, "data-nav-down": "#row-current" }, icon("power"));
  power.addEventListener("press", () => openPowerMenu(power));
  const status = createStatusbar({ withGear: true, onSettings: () => router.go("settings"), extra: power, downloads: true });
  status.gear.setAttribute("data-nav-down", "#row-current");
  const label = h("div.rowlabel");
  const hub = createHub({
    onMain: (entry) => activate(entry),
    onMore: (entry) => openEntryMenu(entry, { anchor: hub.more }),
    onSecond: (entry, kind) => { if (kind === "close") closeEntry(entry); else if (kind === "desktop-mode") desktopMode(); },
    onStoreCard: (c) => router.go("store-item", { store: c.store, id: c.id, card: c.card || c }),
  });
  hub.main.setAttribute("data-nav-up", "#row-current");
  hub.second.setAttribute("data-nav-up", "#row-current");
  hub.more.setAttribute("data-nav-up", "#row-current");
  const widgets = createWidgetBar({
    recent: () => (rows.games ? rows.games.entries : []).filter((e) => e.kind === "game" && !e.system && e.last_played)
      .sort((a, b) => (b.last_played || 0) - (a.last_played || 0)),
  });
  hub.sections.add(widgets.section);
  ensureTrophyScreens().catch((e) => console.error("Trophy screens: " + (e && e.stack || e)));
  const rowsBox = h("div.home-rows");
  const note = h("div.home-note", { hidden: true }, icon("download"), h("span"));
  const backdrop = createBackdrop({ custom: true });
  const el = h("div.home", backdrop.el, head, status.el, rowsBox, label, hub.mini, hub.el, note);

  for (const area of AREAS) {
    rows[area] = createTileRow({
      onChange: (entry, index, info) => showEntry(entry, info),
      onPress: (entry) => {
        if (entry.system || isRunning(entry)) activate(entry);
        else if (!nav.focus(hub.main)) nav.focus(hub.more);
      },
    });
    rows[area].el.dataset.area = area;
    rowsBox.append(rows[area].el);
  }

  const row = () => rows[state.area];

  async function refreshSteam() {
    let out = false;
    try {
      const r = await call("accounts.steam.state");
      out = !!(r && r.known && !r.signedIn);
    } catch (e) { out = false; }
    if (out === state.steamOut) return;
    state.steamOut = out;
    if (state.lastLists) setRows(state.lastLists.games, state.lastLists.apps);
  }

  function activate(entry) {
    if (entry.id === STEAM_LOGIN_ID) openSteamLogin().then(() => refreshSteam());
    else if (entry.id === LIBRARY_TILE.id) router.go("library");
    else if (entry.id === INSTALL_TILE.id) router.go("installer");
    else if (entry.id === FILES_TILE.id) router.go("explorer");
    else if (entry.id === STORE_TILE.id) router.go("store");
    else if (entry.id === GALLERY_TILE.id) router.go("gallery");
    else activateEntry(entry);
  }

  async function fetchLists() {
    const [games, apps, orders] = await Promise.all([
      call("lib.list", { kind: "game", filter: "recent" }).then((r) => (r && r.entries) || []),
      call("lib.list", { kind: "app" }).then((r) => (r && r.entries) || []),
      call("home.order").then((r) => r || {}).catch(() => ({})),
    ]);
    for (const area of AREAS) state.orders[area] = Array.isArray(orders[area]) ? orders[area] : [];
    state.hiddenTiles = new Set(Array.isArray(orders.hidden) ? orders.hidden : []);
    const extra = [];
    for (const j of store.state.store_jobs || []) {
      const id = "steam:" + j.id;
      if (j.store !== "steam" || games.some((e) => e.id === id) || !installJobFor({ id })) continue;
      try { const r = await call("lib.get", { id }); if (r && r.entry) extra.push(r.entry); } catch (e) { }
    }
    return { games: [...extra, ...games], apps };
  }

  function ordered(list, order, freshFirst) {
    if (!order.length) return list;
    const pos = new Map(order.map((id, i) => [id, i]));
    const fresh = list.filter((g) => !pos.has(g.id));
    const known = list.filter((g) => pos.has(g.id)).sort((a, b) => pos.get(a.id) - pos.get(b.id));
    return freshFirst ? [...fresh, ...known] : [...known, ...fresh];
  }
  const rowOf = (a) => (a.tags || []).includes("games-row") ? "games"
    : (a.tags || []).includes("media-row") ? "media" : "apps";
  const inGames = (a) => rowOf(a) === "games";

  async function load() {
    const serial = ++loadSerial;
    let lists = null;
    let code = "";
    try {
      lists = await fetchLists();
    } catch (e) {
      code = (e && e.error) || "";
      notify("sys.log", { level: "warning", text: "[home] lib.list: " + (e && e.message) });
    }
    if (serial !== loadSerial) return;
    clearTimeout(retryTimer);
    if (!lists) {
      state.failed += 1;
      state.failCode = code;
      if (!state.loaded) setRows([], []);
      markCurrent();
      paintNote();
      const wait = retryDelay();
      if (wait) retryTimer = setTimeout(load, wait);
      return;
    }
    state.failed = 0;
    state.failCode = "";
    paintNote();
    setRows(lists.games, lists.apps);
  }

  function retryDelay() {
    if (state.failCode === "Unavailable") return 0;
    if (state.failed <= RETRIES) return RETRY_MS;
    return Math.min(RETRY_SLOW_MAX_MS, RETRY_SLOW_MS * 2 ** Math.min(8, state.failed - RETRIES - 1));
  }

  function setRows(games, apps) {
    state.lastLists = { games, apps };
    const list = withSteamLoginTile([STORE_TILE, ...apps.filter(inGames), ...ordered(games, state.orders.games, true), installTile(), LIBRARY_TILE],
      state.steamOut, SYSTEM);
    const first = list.findIndex((e) => e.kind === "game");
    let last = -1;
    list.forEach((e, i) => { if (e.kind === "game") last = i; });
    rows.games.setEntries(list, { first: Math.max(0, first), last: last < 0 ? undefined : last });
    const appRow = apps.filter((a) => rowOf(a) === "apps");
    const at = appRow.findIndex((a) => a.id === "app:browser");
    if (!state.hiddenTiles.has(FILES_TILE.id)) appRow.splice(at >= 0 ? at + 1 : appRow.findIndex((a) => a.id === "app:bazaar") + 1, 0, FILES_TILE);
    rows.apps.setEntries(ordered(appRow, state.orders.apps, false));
    const mediaRow = apps.filter((a) => rowOf(a) === "media");
    if (!state.hiddenTiles.has(GALLERY_TILE.id)) mediaRow.push(GALLERY_TILE);
    rows.media.setEntries(ordered(mediaRow, state.orders.media, false));
    const initial = !state.loaded;
    state.loaded = true;
    if (initial) document.dispatchEvent(new CustomEvent("couch-home-ready"));
    markCurrent();
    const current = row().current;
    if (!current || current.id !== state.shown) showEntry(current, { instant: true });
    else refreshEntry(current);
    if (initial && nav.scope && nav.scope.el === el) row().focusCurrent();
    else if (initial) state.focusPending = true;
    nav.ensure();
  }

  function queueArt(ids) {
    for (const id of ids) artIds.add(id);
    clearTimeout(artTimer);
    artTimer = setTimeout(async () => {
      const ids2 = new Set(artIds);
      artIds.clear();
      let lists;
      try { lists = await fetchLists(); } catch (e) { return; }
      const changed = [...lists.games, ...lists.apps].filter((e) => ids2.has(e.id));
      const hit = AREAS.flatMap((a) => rows[a].patch(changed));
      const current = row().current;
      if (current && hit.some((e) => e.id === current.id)) refreshEntry(row().current);
    }, 120);
  }

  function markCurrent() {
    for (const area of AREAS) {
      const active = area === state.area;
      rows[area].el.classList.toggle("is-off", !active);
      rows[area].el.inert = !active;
      const old = rows[area].el.querySelector("#row-current");
      if (old) old.removeAttribute("id");
      tabs[area].classList.toggle("is-active", active);
    }
    const tile = row().currentTile;
    if (tile) {
      tile.id = "row-current";
      tile.setAttribute("data-nav-up", "#tab-" + state.area);
    }
    const none = !row().current;
    hub.el.hidden = none;
    label.hidden = none;
  }

  function fillLabel(entry) {
    label.replaceChildren(...[badge(entry.badge), h("span.rowlabel-title.ell", { text: entry.title }), ...marks(entry)].filter(Boolean));
  }

  async function storeArt() {
    let r = null;
    try { r = await call("store.homeArt"); } catch (e) { return; }
    if (!r || !r.ok || !r.hero) return;
    STORE_TILE.art = { hero: String(r.hero) };
    const hit = rows.games.patch([STORE_TILE]);
    if (hit.length && row().current && row().current.id === STORE_TILE.id) refreshEntry(row().current);
  }

  let cardsTimer = null;
  async function storeCards() {
    clearTimeout(cardsTimer);
    cardsTimer = setTimeout(storeCards, CARDS_AGAIN_MS);
    let r = null;
    try { r = await call("store.homeCards"); } catch (e) { return; }
    if (r && Array.isArray(r.cards)) hub.setStoreCards(r.cards);
  }

  function refreshEntry(entry) {
    if (!entry) return;
    hub.setEntry(entry);
    fillLabel(entry);
    backdrop.set(entry);
    loadDetail(entry, 120);
  }

  function loadDetail(entry, delay) {
    clearTimeout(detailTimer);
    if (!entry || entry.system) return;
    detailTimer = setTimeout(async () => {
      try { hub.setDetail(await call("lib.get", { id: entry.id })); } catch (e) { }
    }, delay);
  }

  function showEntry(entry, info = {}) {
    markCurrent();
    state.shown = entry ? entry.id : null;
    if (!entry) { backdrop.set(null, { instant: true }); return; }
    hub.setEntry(entry);
    clearTimeout(labelTimer);
    const fill = () => { fillLabel(entry); label.classList.remove("is-out"); };
    if (info.instant) fill();
    else {
      label.classList.add("is-out");
      labelTimer = after(info.repeat ? "--t-row-fast" : "--t-row", fill);
    }
    backdrop.set(entry, { instant: !!info.instant });
    loadDetail(entry, info.instant ? 0 : cssMs("--t-bg-delay"));
  }

  function switchArea(area) {
    if (area === state.area || !AREAS.includes(area)) { sound.play("edge"); return; }
    const inHead = nav.current && head.contains(nav.current);
    state.area = area;
    markCurrent();
    sound.play("tab");
    showEntry(row().current, {});
    if (inHead) nav.focus(tabs[area]);
    else if (!row().focusCurrent()) nav.focus(tabs[area]);
  }
  for (const area of AREAS) tabs[area].addEventListener("press", () => switchArea(area));

  el.addEventListener("nav-focus", (e) => {
    const open = hub.el.contains(e.target);
    if (!hub.sections.el.contains(e.target)) hub.sections.undeep();
    if (open === state.hubOpen) return;
    state.hubOpen = open;
    el.classList.toggle("is-hub", open);
    head.inert = open;
  });
  rowsBox.addEventListener("nav-move", (e) => {
    const { dir, repeat } = e.detail;
    if (state.moving) { e.preventDefault(); return; }
    if (dir === "left" || dir === "right") { e.preventDefault(); row().move(dir === "right" ? 1 : -1, repeat); }
  });

  function moveRange(area) {
    const list = rows[area].entries;
    if (area !== "games") return [0, list.length - 1];
    let lo = -1;
    let hi = -1;
    list.forEach((e, i) => { if (e.kind === "game" && !e.system) { if (lo < 0) lo = i; hi = i; } });
    return [lo, hi];
  }
  const movable = (area, entry) => !!entry && (area !== "games" || (entry.kind === "game" && !entry.system));
  const rowIds = (area) => rows[area].entries.filter((e) => area !== "games" || (e.kind === "game" && !e.system)).map((e) => e.id);

  function startMove() {
    const area = state.area;
    const entry = row().current;
    if (!movable(area, entry)) return;
    state.moving = { id: entry.id, area };
    rows[area].setMoving(true);
    rows[area].focusCurrent();
    toast({ title: S.tileMove, body: S.tileMoveHint, icon: "info", sound: false });
  }

  function shiftTile(delta, repeat) {
    const area = state.moving.area;
    const [lo, hi] = moveRange(area);
    rows[area].shift(delta, lo, hi, repeat);
  }

  async function endMove(save) {
    const moving = state.moving;
    state.moving = null;
    if (!moving) return;
    rows[moving.area].setMoving(false);
    if (!save) { load(); return; }
    const ids = rowIds(moving.area);
    state.orders[moving.area] = ids;
    try {
      const r = await call("home.setOrder", { [moving.area]: ids });
      if (r && r.ok === false) toast({ title: S.tileMove, body: r.message || S.errorGeneric, icon: "warn" });
      else sound.play("select");
    } catch (e) { toast({ title: S.tileMove, body: (e && e.message) || S.errorGeneric, icon: "warn" }); }
  }

  function tileExtras(entry) {
    if (!movable(state.area, entry)) return [];
    const extra = [{ id: "move", label: S.tileMove }];
    if (state.orders[state.area].length) extra.push({ id: "order-reset", label: S.tileOrderReset });
    if (entry.id === FILES_TILE.id || entry.id === GALLERY_TILE.id) extra.push({ id: "hide-tile", label: S.menuHideApp });
    return extra;
  }

  async function hideTile(entry) {
    try {
      const r = await call("home.setHidden", { id: entry.id, hidden: true });
      if (r && r.ok === false) { toast({ title: entry.title, body: r.message || S.errorGeneric, icon: "warn" }); return; }
    } catch (e) { toast({ title: entry.title, body: (e && e.message) || S.errorGeneric, icon: "warn" }); return; }
    toast({ title: entry.title, body: fmt(S.hiddenAppToast, { title: entry.title }), icon: "eye-off", sound: false, stay: 5000 });
    load();
  }

  async function onTileExtra(id) {
    if (id === "move") startMove();
    else if (id === "hide-tile" && row().current) await hideTile(row().current);
    else if (id === "order-reset") {
      const area = state.area;
      state.orders[area] = [];
      try { await call("home.setOrder", { [area]: [] }); } catch (e) { }
      toast({ title: S.tileOrderReset, body: area === "games" ? S.tileOrderResetDone : S.tileOrderResetDoneRow, icon: "check", sound: false });
      load();
    }
  }

  function onPad(button, ev) {
    if (state.moving) {
      if (button === "left" || button === "right") { shiftTile(button === "right" ? 1 : -1, !!ev.repeat); return true; }
      if (ev.repeat) return true;
      if (button === "cross" || button === "options") endMove(true);
      else if (button === "circle") endMove(false);
      return true;
    }
    if (ev.repeat && button !== "l2" && button !== "r2") return false;
    const inRow = nav.current && rowsBox.contains(nav.current);
    switch (button) {
      case "down":
        if (inRow && ((hub.firstStoreCard && nav.focus(hub.firstStoreCard)) || nav.focus(hub.main) || nav.focus(hub.more))) {
          sound.play("focus");
          return true;
        }
        return false;
      case "l1": switchArea(AREAS[AREAS.indexOf(state.area) - 1]); return true;
      case "r1": switchArea(AREAS[AREAS.indexOf(state.area) + 1]); return true;
      case "l2": if (inRow) row().move(-JUMP, ev.repeat); return true;
      case "r2": if (inRow) row().move(JUMP, ev.repeat); return true;
      case "options":
        if (row().current && (inRow || state.hubOpen)) {
          openEntryMenu(row().current, { anchor: state.hubOpen ? hub.more : row().currentTile,
            extra: inRow ? tileExtras(row().current) : [], onExtra: onTileExtra });
        }
        return true;
      case "touchpad": router.go("library"); return true;
      case "triangle": if (nav.focus(status.gear)) sound.play("focus"); return true;
      case "circle":
        if (!inRow) { if (row().focusCurrent()) sound.play("back"); return true; }
        if (row().index > 0) { row().move(-row().index); }
        return true;
      default: return false;
    }
  }

  function refreshRunning() {
    const ids = new Set((store.state.running || []).map((r) => r.entryId));
    for (const area of AREAS) rows[area].setRunning(ids);
    hub.refresh();
    if (row().current) fillLabel(row().current);
  }

  let lastFront = store.state.foreground || null;
  let returnTimer = null;
  function onForeground(front) {
    const was = lastFront;
    lastFront = front || null;
    if (front || !was) return;
    clearTimeout(returnTimer);
    returnTimer = setTimeout(() => {
      if (uiOpenedRecently() || endingShown() || store.state.foreground || store.state.starting || !store.isRunning(was) || store.isClosing(was)) return;
      returnTo(was);
    }, 150);
  }
  function returnTo(id) {
    const area = AREAS.find((a) => rows[a].entries.some((e) => e.id === id));
    if (!area) return;
    router.backTo("home");
    if (area !== state.area) state.area = area;
    rows[area].select(id);
    markCurrent();
    showEntry(row().current, { instant: true });
    if (!nav.focus(hub.main)) row().focusCurrent();
  }

  function onEvent(event, payload) {
    if (event === "lib.changed") {
      if (payload && payload.reason === "art" && Array.isArray(payload.ids)) queueArt(payload.ids);
      else load();
    } else if (event === "app.changed") refreshRunning();
    else if (event === "home.changed") load();
    else if (event === "accounts.steam.profile.changed") refreshSteam();
    else if (event === "state" && payload && ("running" in payload || "foreground" in payload)) {
      refreshRunning();
      if ("foreground" in payload) onForeground(payload.foreground);
    }
    else if (event === "ui.open") clearTimeout(returnTimer);
    else if (event === "trophies.changed") { forgetTrophies(payload && payload.id); widgets.invalidate(); }
  }

  const installingNow = () => (store.state.store_jobs || []).filter((j) => j.store === "steam" && installJobFor({ id: "steam:" + j.id })).map((j) => j.id).sort().join(",");
  let installingIds = installingNow();
  const unsubInstalling = store.subscribe(["store_jobs"], () => {
    const ids = installingNow();
    if (ids !== installingIds) { installingIds = ids; load(); }
  });
  const unsubJobs = store.subscribe(["jobs"], () => {
    const hit = rows.games.patch([installTile()]);
    if (hit.length && row().current && row().current.id === INSTALL_TILE.id) refreshEntry(row().current);
  });
  function paintNote() {
    const job = store.state.art_job;
    const failed = state.failed > 0;
    note.hidden = !job && !failed;
    note.classList.toggle("is-warn", failed);
    setIcon(note.firstChild, failed ? "warn" : "download");
    if (failed) note.lastChild.textContent = S.homeFailed;
    else if (job) note.lastChild.textContent = fmt(S.homeArtJob, { done: job.done || 0, total: job.total || 0 });
  }
  const unsubArt = store.subscribe(["art_job"], paintNote);
  const unsubWidgets = store.subscribe(["widgets"], () => widgets.apply());
  paintNote();

  load();
  refreshSteam();
  storeArt();
  storeCards();
  return {
    el, onPad, onEvent,
    onShow(info) {
      backdrop.setActive(true);
      if (state.focusPending && state.loaded && row().current) { state.focusPending = false; row().focusCurrent(); }
      nav.ensure();
      if (info && info.back) loadDetail(row().current, 0);
      if (info && info.back && state.failed && state.failCode !== "Unavailable") load();
    },
    onHide() { backdrop.setActive(false); },
    destroy() { status.destroy(); backdrop.destroy(); unsubJobs(); unsubInstalling(); unsubArt(); unsubWidgets(); clearTimeout(retryTimer); clearTimeout(artTimer); clearTimeout(returnTimer); clearTimeout(cardsTimer); },
  };
}

export default { id: "home", create };
