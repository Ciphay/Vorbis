// Settings (07 section 4 and 11.7). One generic renderer: areas and rows come
// from Python (settings.categories / settings.page), the page knows no individual setting.
//   "settings"       root (07 4.1): one column in the middle, the areas with an icon
//   "settings-page"  an area or a subpage (07 4.2): on the left the areas for orientation
//                    (display only, the area is highlighted), on the right the rows with the focus; title =
//                    name of the page, small above it the way there. Left or Circle: one level back.
// Cross or Right on an area opens it as a screen of its own (so Circle always goes back
// exactly one level). Between page and subpage only the title and the right column change
// (css/settings.css).
//
// The result of settings.set / settings.action is evaluated by evaluate() (docs/RPC.md):
//   rows (+rows_page)  replaces the rows if it is the open page
//   error + message    error dialog          message alone   notice at the top right
//   trial              confirmation with countdown, answer via settings.action {id: trial.row, value}
//   page               open this page        ui (+params)       screen of its own, if registered (E103)
//   notes              "What's new" (E133): changelog to page through (components/update-notes.js)
//   confirm            (if the core itself asks) confirmation, then once more with confirmed
import { h, hint } from "../core/dom.js";
import { call, on, role } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S } from "../core/strings.js";
import { createRowList } from "../components/rows.js";
import { confirm, messageDialog, trialDialog } from "../components/dialog.js";
import { toast } from "../components/toast.js";
import { askText } from "../components/osk-input.js";
import { showUpdateNotes, watchWhatsNew } from "../components/update-notes.js";
import displayArea from "./display-area.js";

router.register(displayArea);
// E133: after an update, once "Vorbis OS X ist installiert" in the Home (sys.state.whatsnew). main.js loads this module
// when the Home starts; the notice belongs to the settings (Updates area)
if (role === "home") watchWhatsNew();      // the notice is the Home's, not of the settings opened over a game

const LOAD_HINT_MS = 300;        // erst danach erscheint „Wird geladen …“
const SLOW_HINT_MS = 8000;       // if a page does not answer for this long, the placeholder says so
const TRIAL_KEEP = "trial-keep";
const TRIAL_REVERT = "trial-revert";
function hints(...items) {
  return h("div.hints", items.map(([glyph, text]) => hint(glyph, text)));
}

// On-screen keyboard for a text row (components/osk-input.js). On cancel the old
// value stays; hidden rows (secret) start empty, their value never reaches the page.
// learn: false (E100): identifiers like the itch.io app identifier do not end up in the learned words
const askRow = (row) => askText({ title: row.label, initial: row.value, secret: row.secret, learn: row.learn !== false });

// Open settings screens, the bottom one first (for results with "page")
const openScreens = [];

// ---------------------------------------------------------------- Bildschirm
// source: {id, title, crumb?, fetch(id) -> {title, rows}, set(row, value), action(row, value?),
//          text?(row), watch?(reload), unwatch?(),
//          categories?() -> [{id, label, icon}]   root: areas on the left with focus, preview on the right
//          context?: {categories, selected, scroll} page of an area: areas on the left as display
//          rows?: [Row]                            already known rows (show immediately, then fetch anew)
//          keepTitle?: bool}                       title stays, even if the page names a different one
// Without categories and context: one column in place of the right one (game settings).
export function createPageScreen(source) {
  const mode = typeof source.categories === "function" ? "root" : (source.context ? "page" : "single");
  const context = source.context || null;
  const title = h("h1.set-title.ell", { text: source.title || "" });
  const crumb = h("div.set-crumb.ell", { text: source.crumb || "", hidden: !source.crumb });
  let rightId = mode === "root" ? null : source.id;
  let shownId = null;           // Seite, deren Zeilen gerade rechts stehen
  let pageTitle = source.title || "";
  let serial = 0;
  let waitTimer = null;
  let slowTimer = null;
  let scope = null;            // Fokus-Bereich dieses Bildschirms (vom Router)
  let categories = context ? context.categories || [] : [];
  let closed = false;
  // Scroll position of the areas as on the screen below; only applies once the list is in the document
  let pendingScroll = context && Number.isFinite(context.scroll) ? context.scroll : null;
  const unsubs = [];

  const right = createRowList({
    onSet: (row, value) => source.set(row, value),
    onAction: (row) => source.action(row),
    onResult: (row, result) => { evaluate(row, result); },
    onText: (row) => (source.text ? source.text(row) : askRow(row)),
    onPage: (row) => openSub(row.page || row.id, row.label),
    onError: (text, row) => showError(row, text),
    onHeld: (node) => { if (scope) scope.last = node; },
    emptyText: S.settingsEmpty,
    alwaysFocus: mode !== "root",
  });
  right.el.setAttribute("data-focus-group", "");
  right.scrollbar.classList.add("set-scroll");
  const rightBox = h("div.set-right", right.el);

  // Root (07 4.1): one column in the middle, every area with an icon; only the page of an
  // area has two columns (4.2), there the areas on the left serve as signposts.
  // The list stays empty only if the core does not deliver the areas: then its sentence is in it.
  const left = mode === "single" ? null : createRowList({ onPress: () => true, emptyText: S.unavailable, alwaysFocus: mode === "root" });
  const leftBox = left ? h(mode === "root" ? "div.set-root" : "div.set-left", left.el) : null;
  if (left) {
    left.el.classList.add(mode === "root" ? "is-root" : "is-left");
    left.el.setAttribute("data-focus-group", "");
    if (mode === "page") leftBox.inert = true;
    if (mode === "root") left.scrollbar.classList.add("set-root-scroll");
  }
  const el = h("div.settings" + (mode === "page" ? ".is-two.is-sub" : "") + (mode === "root" ? ".is-root" : ""),
    crumb, title, leftBox,
    mode === "root" ? null : rightBox, mode === "root" ? left.scrollbar : right.scrollbar,
    hints(["btn-cross", mode === "root" ? S.hintOpen : S.select], ["btn-circle", S.hintBack]));

  // ---------------------------------------------------------------- Laden
  function lockedRow(text) {
    return { id: "_unavailable", type: "info", label: text || S.settingsLoadFailed, enabled: false };
  }

  function stopWaiting() {
    clearTimeout(waitTimer);
    clearTimeout(slowTimer);
  }

  async function loadRight(id) {
    if (id === null || id === undefined || closed) return;
    const mine = ++serial;
    const fresh = id !== shownId;
    rightId = id;
    stopWaiting();
    if (fresh) {
      // Nothing to show yet: placeholder whose text appears only after 300 ms. If rows
      // of another page are there, they stay for that long (no flicker on fast pages).
      if (shownId === null) right.setLoading();
      else waitTimer = setTimeout(() => { if (mine === serial) right.setLoading(0); }, LOAD_HINT_MS);
    }
    // If the core hangs (all worker threads busy), this is shown instead of an empty page
    slowTimer = setTimeout(() => {
      if (mine === serial && (fresh || right.loading)) right.setLoading(0, S.setSlow);
    }, SLOW_HINT_MS);
    const show = (page) => {
      stopWaiting();
      shownId = id;
      pageTitle = (page && page.title) || pageTitle;
      if (page && page.title && (mode === "single" || (mode === "page" && !source.keepTitle && !source.title))) title.textContent = page.title;
      right.setRows((page && page.rows) || []);
      nav.ensure();
    };
    let page;
    try {
      // fetch(id, early): a page that has its local rows ready before the slow (network) ones calls early({title, rows}) to show them at once
      page = await source.fetch(id, (early) => { if (early && mine === serial && !closed) show(early); });
    } catch (e) {
      page = { title: "", rows: [lockedRow(e && e.message)] };
    }
    if (mine !== serial || closed) return;
    show(page);
  }

  function categoryRows() {
    // On the root with an icon (settings.categories delivers it per area), on the left on a page without
    return categories.map((c) => ({ id: c.id, type: "page", label: c.label, icon: mode === "root" && c.icon ? c.icon : undefined }));
  }

  async function load() {
    if (mode === "single") { await loadRight(source.id); return; }
    if (mode === "page") {
      left.setRows(categoryRows());
      markSelected();
      paintDots();
      // The root's preview already knows the rows: show immediately, fetch fresh in the background
      if (Array.isArray(source.rows)) {
        right.setRows(source.rows);
        shownId = source.id;
        nav.ensure();
      }
      await loadRight(source.id);
      return;
    }
    // Root: until the areas are there, a placeholder (its text appears only after 300 ms)
    left.setLoading();
    try {
      categories = (await source.categories()) || [];
    } catch (e) {
      categories = [];
      if (closed) return;
      // The core's sentence stands there as a locked row with focus; Circle goes back
      left.setRows([lockedRow((e && e.message) || S.setUnavailable)]);
      nav.ensure();
      return;
    }
    if (closed) return;
    left.setRows(categoryRows());
    paintDots();
    nav.ensure();
  }

  // ---------------------------------------------------------------- Result of set / action
  function showError(row, text) {
    sound.play("error");
    return messageDialog({ title: (row && row.label) || S.setErrorTitle, text: text || S.settingsFailed });
  }

  async function evaluate(row, result) {
    if (!result || typeof result !== "object" || closed) return;
    const forPage = result.rows_page === undefined || result.rows_page === null || result.rows_page === rightId;
    if (Array.isArray(result.rows) && forPage) right.setRows(result.rows);
    else if (result.refresh) loadRight(rightId);
    // The core first wants a confirmation (came without confirmed; also together with error): ask with its
    // sentence, then once more with confirmed. Rows of type confirm-action have already been asked by the page.
    if (result.confirm && typeof result.confirm === "object" && row && !row.confirmed && row.type !== "confirm-action") {
      const c = result.confirm;
      if (await confirm({ title: c.title || row.label, text: c.text || "", ok: c.ok || row.label, cancel: c.cancel })) {
        const again = { ...row, confirmed: true };
        await answer(again, () => source.action(again));
      }
      return;
    }
    if (result.error) { await showError(row, result.message); return; }
    if (result.notes && typeof result.notes === "object") { await showUpdateNotes(result.notes); return; }
    if (result.message) toast({ title: pageTitle || title.textContent, body: String(result.message), icon: "info" });
    if (result.trial) { await runTrial(row, result.trial); return; }
    // E103: every registered screen (display-area, setup-welcome, backup, cleanup …) with params;
    // an unknown one (part still missing) does nothing
    if (typeof result.ui === "string" && router.known(result.ui)) {
      router.go(result.ui, result.params && typeof result.params === "object" ? result.params : {});
    }
    else if (result.page) gotoPage(String(result.page));
  }

  async function answer(row, send) {
    let result;
    try {
      result = await send();
    } catch (e) {
      await showError(row, e && e.message);
      return;
    }
    await evaluate(row, result);
  }

  // Trial period: the change already applies. Without “Keep” the core takes it back; the answer
  // goes out anyway, so that it does not wait until the end of the deadline.
  async function runTrial(row, trial) {
    const keep = await trialDialog({ title: trial.text, text: trial.detail, seconds: Number(trial.seconds) || 15 });
    const target = { id: trial.row || (row && row.id), label: row && row.label };
    await answer(target, () => source.action(target, keep ? TRIAL_KEEP : TRIAL_REVERT));
  }

  // ---------------------------------------------------------------- Unterseiten
  function trail() {
    if (mode === "root") return S.settings;
    return (source.crumb ? source.crumb + S.crumbSep : "") + title.textContent;
  }

  function openSub(pageId, label) {
    if (!pageId || closed) return;
    const ctx = context ? { ...context, scroll: left.scrollTop } : null;
    router.go("settings-page", { id: pageId, title: label || "", crumb: trail(), context: ctx });
  }

  // Open an area of the root (Cross or Right). The page scrolls its left list itself so that
  // the area is visible (the root has a different grid).
  function openCategory(row) {
    if (!row || row.id === undefined || row.id === "" || closed) { sound.play("edge"); return; }
    router.go("settings-page", {
      id: row.id, title: row.label, crumb: S.settings, keepTitle: true,
      context: { categories, selected: row.id },
    });
  }

  // Result {page}: if the page is already open underneath (after pairing, back to the list of
  // devices), go back there and reload; otherwise open as a subpage.
  function gotoPage(pageId) {
    const alive = openScreens.filter((s) => s.alive());
    const target = [...alive].reverse().find((s) => s.shows(pageId));
    if (!target) { openSub(pageId, ""); return; }
    while (router.top && router.top.inst !== target.api && router.top.id === "settings-page") router.back();
    target.reload();
  }

  // ---------------------------------------------------------------- Areas (root and signposts)
  // On a page the area it belongs to stays highlighted on the left
  function markSelected() {
    if (!left || mode !== "page") return;
    for (const node of left.el.querySelectorAll(".row")) {
      const row = left.rowOf(node);
      node.classList.toggle("is-selected", !!row && row.id === context.selected);
    }
  }
  // Badge on the "Updates" area (E133; without it, as before, on "System") while an update is available (as on the gear)
  function paintDots() {
    if (!left) return;
    const own = categories.some((c) => c && c.id === "updates") ? "updates" : "system";
    for (const id of ["updates", "system"]) {
      const node = left.nodeOf(id);
      if (node) node.classList.toggle("has-dot", id === own && !!store.state.update_available);
    }
  }

  if (mode === "root") {
    left.el.addEventListener("press", (e) => {
      const row = left.rowOf(e.target.closest(".row"));
      if (!row) { e.detail.sound = null; return; }
      openCategory(row);
    });
    left.el.addEventListener("nav-move", (e) => {
      if (e.detail.dir === "right") {
        e.preventDefault();
        if (e.detail.repeat) return;
        const row = left.rowOf(e.target.closest(".row"));
        if (row) { sound.play("select"); openCategory(row); } else sound.play("edge");
      } else if (e.detail.dir === "left") { e.preventDefault(); sound.play("edge"); }
    });
  }
  right.el.addEventListener("nav-move", (e) => {
    if (e.defaultPrevented) return;        // Regler behandeln Links/Rechts selbst
    if (e.detail.dir === "left") {
      e.preventDefault();
      // Left leads to where one came from (07 4.2); a column without a left list bumps against
      if (mode === "page" && !e.detail.repeat) { sound.play("back"); router.back(); } else sound.play("edge");
    } else if (e.detail.dir === "right") { e.preventDefault(); sound.play("edge"); }
  });

  function onPad(button, ev) {
    if (button === "l2" || button === "r2") {
      const inLeft = !!left && !!nav.current && left.el.contains(nav.current);
      return (inLeft ? left : right).page(button === "r2" ? 1 : -1);
    }
    return false;
  }

  // settings.changed: re-fetch the open page; the focus stays on its row (rows.js)
  unsubs.push(on("settings.changed", (p) => {
    const page = p && p.page;
    if (rightId !== null && (!page || page === rightId)) loadRight(rightId);
  }));
  if (left) unsubs.push(store.subscribe(["update_available"], paintDots));
  if (source.watch) source.watch(() => loadRight(rightId));

  const api = {
    el, onPad,
    onShow(info) {
      if (!scope && router.top && router.top.inst === api) scope = router.top.scope;
      nav.ensure();
      right.update();
      // Subpage: on the left exactly as on the page below; page of an area: this area in view
      if (left && pendingScroll !== null) { left.setScroll(pendingScroll); pendingScroll = null; }
      else if (left && mode === "page" && !(info && info.back)) left.show(context.selected);
      else if (left) left.update();
      // Back from a subpage: values may have changed there
      if (info && info.back && rightId !== null) loadRight(rightId);
    },
    destroy() {
      closed = true;
      stopWaiting();
      for (const u of unsubs) u();
      if (source.unwatch) source.unwatch();
      const at = openScreens.indexOf(entry);
      if (at >= 0) openScreens.splice(at, 1);
    },
  };
  const entry = {
    api,
    alive: () => el.isConnected && !el.classList.contains("is-back-leave"),
    shows: (id) => mode !== "root" && id === rightId,
    reload() { loadRight(rightId); },
  };
  openScreens.push(entry);

  load();
  return api;
}

function settingsSource(extra) {
  return {
    fetch: (id) => call("settings.page", { id }),
    set: (row, value) => call("settings.set", { id: row.id, value }),
    // Rows with confirmation have already been asked by the page: that is what confirmed says (the core may rely on that)
    action: (row, value) => {
      const params = { id: row.id };
      if (value !== undefined) params.value = value;
      if (row.type === "confirm-action" || row.confirmed) params.confirmed = true;
      return call("settings.action", params);
    },
    ...extra,
  };
}

function createRoot() {
  return createPageScreen(settingsSource({
    id: null, title: S.settings,
    categories: async () => ((await call("settings.categories")) || {}).categories || [],
  }));
}

function createPage(params) {
  return createPageScreen(settingsSource({
    id: params.id, title: params.title, crumb: params.crumb, context: params.context || null,
    rows: params.rows || null, keepTitle: !!params.keepTitle,
  }));
}

export const settingsRoot = { id: "settings", create: createRoot };
export const settingsPage = { id: "settings-page", create: createPage };
