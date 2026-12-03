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
if (role === "home") watchWhatsNew();

const LOAD_HINT_MS = 300;
const SLOW_HINT_MS = 8000;
const TRIAL_KEEP = "trial-keep";
const TRIAL_REVERT = "trial-revert";
function hints(...items) {
  return h("div.hints", items.map(([glyph, text]) => hint(glyph, text)));
}

const askRow = (row) => askText({ title: row.label, initial: row.value, secret: row.secret, learn: row.learn !== false });

const openScreens = [];

export function createPageScreen(source) {
  const mode = typeof source.categories === "function" ? "root" : (source.context ? "page" : "single");
  const context = source.context || null;
  const title = h("h1.set-title.ell", { text: source.title || "" });
  const crumb = h("div.set-crumb.ell", { text: source.crumb || "", hidden: !source.crumb });
  let rightId = mode === "root" ? null : source.id;
  let shownId = null;
  let pageTitle = source.title || "";
  let serial = 0;
  let waitTimer = null;
  let slowTimer = null;
  let scope = null;
  let categories = context ? context.categories || [] : [];
  let closed = false;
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
      if (shownId === null) right.setLoading();
      else waitTimer = setTimeout(() => { if (mine === serial) right.setLoading(0); }, LOAD_HINT_MS);
    }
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
      page = await source.fetch(id, (early) => { if (early && mine === serial && !closed) show(early); });
    } catch (e) {
      page = { title: "", rows: [lockedRow(e && e.message)] };
    }
    if (mine !== serial || closed) return;
    show(page);
  }

  function categoryRows() {
    return categories.map((c) => ({ id: c.id, type: "page", label: c.label, icon: mode === "root" && c.icon ? c.icon : undefined }));
  }

  async function load() {
    if (mode === "single") { await loadRight(source.id); return; }
    if (mode === "page") {
      left.setRows(categoryRows());
      markSelected();
      paintDots();
      if (Array.isArray(source.rows)) {
        right.setRows(source.rows);
        shownId = source.id;
        nav.ensure();
      }
      await loadRight(source.id);
      return;
    }
    left.setLoading();
    try {
      categories = (await source.categories()) || [];
    } catch (e) {
      categories = [];
      if (closed) return;
      left.setRows([lockedRow((e && e.message) || S.setUnavailable)]);
      nav.ensure();
      return;
    }
    if (closed) return;
    left.setRows(categoryRows());
    paintDots();
    nav.ensure();
  }

  function showError(row, text) {
    sound.play("error");
    return messageDialog({ title: (row && row.label) || S.setErrorTitle, text: text || S.settingsFailed });
  }

  async function evaluate(row, result) {
    if (!result || typeof result !== "object" || closed) return;
    const forPage = result.rows_page === undefined || result.rows_page === null || result.rows_page === rightId;
    if (Array.isArray(result.rows) && forPage) right.setRows(result.rows);
    else if (result.refresh) loadRight(rightId);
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

  async function runTrial(row, trial) {
    const keep = await trialDialog({ title: trial.text, text: trial.detail, seconds: Number(trial.seconds) || 15 });
    const target = { id: trial.row || (row && row.id), label: row && row.label };
    await answer(target, () => source.action(target, keep ? TRIAL_KEEP : TRIAL_REVERT));
  }

  function trail() {
    if (mode === "root") return S.settings;
    return (source.crumb ? source.crumb + S.crumbSep : "") + title.textContent;
  }

  function openSub(pageId, label) {
    if (!pageId || closed) return;
    const ctx = context ? { ...context, scroll: left.scrollTop } : null;
    router.go("settings-page", { id: pageId, title: label || "", crumb: trail(), context: ctx });
  }

  function openCategory(row) {
    if (!row || row.id === undefined || row.id === "" || closed) { sound.play("edge"); return; }
    router.go("settings-page", {
      id: row.id, title: row.label, crumb: S.settings, keepTitle: true,
      context: { categories, selected: row.id },
    });
  }

  function gotoPage(pageId) {
    const alive = openScreens.filter((s) => s.alive());
    const target = [...alive].reverse().find((s) => s.shows(pageId));
    if (!target) { openSub(pageId, ""); return; }
    while (router.top && router.top.inst !== target.api && router.top.id === "settings-page") router.back();
    target.reload();
  }

  function markSelected() {
    if (!left || mode !== "page") return;
    for (const node of left.el.querySelectorAll(".row")) {
      const row = left.rowOf(node);
      node.classList.toggle("is-selected", !!row && row.id === context.selected);
    }
  }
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
    if (e.defaultPrevented) return;
    if (e.detail.dir === "left") {
      e.preventDefault();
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
      if (left && pendingScroll !== null) { left.setScroll(pendingScroll); pendingScroll = null; }
      else if (left && mode === "page" && !(info && info.back)) left.show(context.selected);
      else if (left) left.update();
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
