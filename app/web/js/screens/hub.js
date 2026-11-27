// Game page: hub of a single entry as its own screen (from the game library).
// Looks like Home with the hub open (07 section 2.4, state B), with animated background.
// E123: the sections ("About the game", "News") load right away; the trailer runs after the rest time.
import { h } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { createHub } from "../components/hub.js";
import { createStatusbar } from "../components/statusbar.js";
import { createBackdrop } from "../components/backdrop.js";
import { activateEntry, openEntryMenu, closeEntry, desktopMode } from "../components/entry-actions.js";

function create(params) {
  let entry = params.entry;
  const backdrop = createBackdrop();
  const hub = createHub({
    onMain: (e) => activateEntry(e),
    onMore: (e) => openEntryMenu(e, { anchor: hub.more }),
    onSecond: (e, kind) => { if (kind === "close") closeEntry(e); else if (kind === "desktop-mode") desktopMode(); },
  });
  const status = createStatusbar({});
  const el = h("div.hub-screen", backdrop.el, status.el, hub.mini, hub.el);
  let serial = 0;

  function paint() {
    hub.setEntry(entry);
    backdrop.set(entry, { instant: true });
  }

  async function load() {
    const mine = ++serial;
    try {
      const detail = await call("lib.get", { id: entry.id });
      if (mine !== serial) return;
      if (detail && detail.entry) {
        entry = detail.entry;
        paint();
        hub.setDetail(detail);
        // If the entry was hidden, there is nothing left to do here
        if (entry.hidden && !params.entry.hidden && router.top && router.top.inst === api) router.back();
      }
    } catch (e) {
      // The entry no longer exists (deleted) or the core does not answer: back
      if (mine === serial && router.top && router.top.inst === api) router.back();
    }
    nav.ensure();
  }

  function onPad(button, ev) {
    if (button === "options" && !ev.repeat) { openEntryMenu(entry, { anchor: hub.more }); return true; }
    return false;
  }
  function onEvent(event, payload) {
    if (event === "lib.changed") {
      // Images of other entries are none of this page's business
      if (payload && payload.reason === "art" && Array.isArray(payload.ids) && !payload.ids.includes(entry.id)) return;
      load();
    } else if (event === "app.changed" || (event === "state" && payload && "running" in payload)) hub.refresh();
  }

  const api = {
    el, onPad, onEvent,
    // Back (e.g. from the game settings): marks and cards fresh from lib.get
    onShow(info) { backdrop.setActive(true); nav.ensure(); if (info && info.back) load(); },
    onHide() { backdrop.setActive(false); },
    destroy() { status.destroy(); backdrop.destroy(); hub.destroy(); },
  };
  paint();
  hub.open();
  load();
  return api;
}

export default { id: "hub", create };
