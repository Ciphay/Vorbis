// Control Center (07 section 3 and 11.4): toolbar at the bottom, cards above it; Cross on an
// icon opens its panel above the bar, the cards move out of the way. Circle closes the
// panel or the Control Center, PS closes everything (overlay.js).
//   Cards    all running games/apps (the one running in front first: resume, the others: switch),
//            installation, choose launch file, load images, Recently played, last opened app (subline
//            "Apps" or “Media” by the row of the app on the Home page, E140).
//            No card "Zum Home-Bildschirm" (wish 2026-10-29: "the bar is enough", first icon).
//            More than MAX_CARDS: the row moves with the focus (--fx-x), so the focused one stays visible
//   Bar      Home · Switcher · Notifications · Downloads · Sound · Microphone · Discord (only with “Use Discord”,
//            sys.state.discord.enabled; E139, agreed on 2026-10-29) · TV (only enabled and
//            paired, sys.state.tv {enabled, paired}; E142, agreed on 2026-10-30) · Accessories · Performance ·
//            Mouse mode (only if an app is in front; Cross toggles, Triangle shows the mapping) ·
//            Settings (opens them on the Home page) · Power
//   top right  network (kind and state as text), controller battery, clock
// params (overlay.open): {entryId, section?: "power", byPowerKey?: true}
// The scenarios in tests/e2e/core (cc_goto) read the order of the icons: only insert new icons
// after agreement.
import { h, hint, icon, setIcon, cssPx, after } from "../core/dom.js";
import { call, on } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { artBox } from "../components/art.js";
import { createRowList } from "../components/rows.js";
import { createStatusbar } from "../components/statusbar.js";
import { toast } from "../components/toast.js";
import { launchEntry } from "../components/entry-actions.js";
import { PANELS, resume, jobActive, jobText, artJobPercent, artJobText, downloadActive, downloadText } from "./panels.js";
import { openPowerMenu } from "./power-menu.js";

const MAX_CARDS = 4;            // this many fit side by side (first card at x=84, focused 432 wide)

function iconDefs(withMouse, withDiscord, withTv) {
  return [
    { id: "home", icon: "home", label: S.ccHome },
    { id: "switcher", icon: "switcher", label: S.ccSwitcher, panel: true },
    { id: "friends", icon: "friends", label: S.ccFriends, panel: true },
    { id: "notifications", icon: "bell", label: S.ccNotifications, panel: true },
    { id: "downloads", icon: "download", label: S.ccDownloads, panel: true },
    { id: "sound", icon: "sound", label: S.ccSound, panel: true },
    // Microphone (07 11.4, icon 6): input device, level, mute from the settings page audio.mic
    { id: "mic", icon: "mic", label: S.ccMic, panel: true },
    // E139: Discord (buttons for mute and sound, open Discord); without the switch the icon does not exist
    withDiscord ? { id: "discord", icon: "chat", label: S.ccDiscord, panel: true } : null,
    // E142: TV (volume, input, on/off over the home network); only enabled and paired
    withTv ? { id: "tv", icon: "tv", label: S.ccTv, panel: true } : null,
    { id: "accessories", icon: "gamepad", label: S.ccAccessories, panel: true },
    { id: "performance", icon: "speed", label: S.ccPerformance, panel: true },
    withMouse ? { id: "mouse", icon: "mouse", label: S.ccMouse } : null,
    // Launcher settings (wish 2026-10-21): like the gear on the Home page, so opened there
    { id: "settings", icon: "gear", label: S.ccSettings },
    { id: "power", icon: "power", label: S.ccPower },
  ].filter(Boolean);
}

export function createControlCenter(params, api) {
  const status = createStatusbar({ netText: true });
  const cards = h("div.cc-cards", { "data-focus-group": true });
  const label = h("div.cc-label", { hidden: true });
  // Addition above the name of the mouse icon: Triangle shows the mapping
  const keyHint = h("div.cc-keyhint", { hidden: true }, icon("btn-triangle"), h("span", { text: S.ccMouseKeys }));
  const bar = h("div.cc-bar", { "data-focus-group": true });
  const panelHost = h("div.cc-panel-host");
  const el = h("div.cc", h("div.cc-dim"), status.el, cards, panelHost, keyHint, label, bar);
  const front = params.entryId || store.state.foreground || null;
  const tvState = store.state.tv || {};
  const ICONS = iconDefs(!!front, !!(store.state.discord && store.state.discord.enabled === true),
    tvState.enabled === true && tvState.paired === true);
  const iconEls = new Map();
  const entries = new Map();        // entries of the running apps (for images and titles)
  let panel = null;                 // {id, el, scope, list, unsubs, refresh}
  let closed = false;
  let touched = false;              // has anyone pressed a key yet?
  const unsubs = [];

  const fail = (e) => toast({ title: S.error, body: (e && e.message) || S.errorGeneric, icon: "warn", sound: "error" });
  const note = (text, title) => toast({ title: title || "", body: text, icon: "info" });

  // ---------------------------------------------------------------- Bar
  for (const def of ICONS) {
    const node = h("div.cc-icon", { "data-focus": true, dataset: { id: def.id } }, icon(def.icon), h("span.cc-dot"));
    if (def.id === "home") node.setAttribute("data-focus-default", "");
    node.addEventListener("press", () => activate(def.id));
    iconEls.set(def.id, node);
    bar.append(node);
  }

  let thumbKey = "";
  function paintBar() {
    const st = store.state;
    iconEls.get("notifications").classList.toggle("has-dot", (st.notifications || 0) > 0);
    iconEls.get("friends").classList.toggle("has-dot", !!st.friends && ((st.friends.unread || 0) + (st.friends.requests || 0)) > 0);
    iconEls.get("downloads").classList.toggle("has-dot", (st.jobs || []).some((j) => jobActive(j) || j.state === "needs-choice") || !!st.art_job || (st.store_jobs || []).length > 0
      || (st.downloads || []).some(downloadActive));
    if (iconEls.has("mouse")) iconEls.get("mouse").classList.toggle("is-on", !!st.mouseMode);
    setIcon(iconEls.get("sound").querySelector(".ic"), st.volume && st.volume.muted ? "sound-off" : "sound");
    // Switcher shows the image of the app that is in front or ran last
    const sw = iconEls.get("switcher");
    const run = (st.running || []).find((r) => r.entryId === st.foreground) || (st.running || [])[0];
    const entry = run && entries.get(run.entryId);
    // Rebuild only when the app or image changes: volume or download progress redraw the
    // bar often, and until the new image was decoded, the preview image blinked
    const key = entry ? entry.id + "|" + JSON.stringify(entry.art || {}) : "";
    if (key === thumbKey) return;
    thumbKey = key;
    const old = sw.querySelector(".cc-thumb");
    if (old) old.remove();
    sw.classList.toggle("has-thumb", !!entry);
    if (entry) sw.prepend(h("div.cc-thumb", artBox(entry, { withTitle: false })));
  }

  function showLabel() {
    const cur = nav.current;
    const def = cur && bar.contains(cur) ? ICONS.find((d) => d.id === cur.dataset.id) : null;
    label.hidden = !def || !!panel;
    keyHint.hidden = label.hidden || def.id !== "mouse";
    if (!def || panel) return;
    label.textContent = def.id === "mouse" ? (store.state.mouseMode ? S.ccMouseOn : S.ccMouseOff) : def.label;
    const r = cur.getBoundingClientRect();
    label.style.left = r.left + r.width / 2 + "px";
    keyHint.style.left = label.style.left;
  }
  el.addEventListener("nav-focus", showLabel);
  // Down from a card always leads to the bar (onto the most recently used icon): The
  // focused card is taller than its neighbors, by position the neighbor card would otherwise be "below"
  let lastIcon = null;
  bar.addEventListener("nav-focus", (e) => { lastIcon = e.target.closest(".cc-icon"); });
  cards.addEventListener("nav-move", (e) => {
    if (e.detail.dir !== "down") return;
    e.preventDefault();
    const target = lastIcon && lastIcon.isConnected ? lastIcon : iconEls.get("home");
    if (nav.focus(target, { dir: "down" })) sound.play("focus");
  });

  // ---------------------------------------------------------------- Cards
  function card(def) {
    const percent = def.progress !== undefined ? h("span.cc-card-pct", { text: def.progressText || "" }) : null;
    const node = h("div.cc-card", { "data-focus": true, dataset: { id: def.id } },
      h("div.cc-card-art", def.entry ? artBox(def.entry, { withTitle: false }) : h("div.art.is-sys", icon(def.icon || "home"))),
      h("div.cc-card-text",
        h("div.cc-card-sub.ell", { text: def.sub || "" }),
        h("div.cc-card-title.clamp2", { text: def.title }),
        def.progress !== undefined ? h("div.cc-card-progress", h("div.progress" + (def.busy ? ".is-busy" : ""), { style: { "--p": def.progress / 100 } }, h("i")), percent) : null));
    node.addEventListener("press", def.action);
    return node;
  }

  let cardKey = "";
  function paintCards() {
    const st = store.state;
    const running = [];
    // All running apps (2026-10-29: before, only two), the one running in front first
    // A game that is still starting counts as the one in front: its loading screen is what is behind the Control Center
    const frontId = st.foreground || st.starting || null;
    const runs = [...(st.running || [])].sort((a, b) => (b.entryId === frontId) - (a.entryId === frontId));
    for (const run of runs) {
      const entry = entries.get(run.entryId) || { id: run.entryId, title: run.title, kind: run.kind === "game" || run.kind === "emulator" ? "game" : "app", art: {} };
      const isFront = run.entryId === frontId;
      running.push({
        id: "run:" + run.entryId, entry, sub: run.title, key: entries.has(run.entryId),
        title: run.closing ? (run.syncing ? S.syncing : S.closing) : isFront ? S.ccCardResume : S.ccCardSwitch,
        // In front: only close (back into the game). Otherwise: bring to front. If it is just being ended: nothing.
        action: () => {
          if (run.closing) return;
          if (isFront) api.close();
          else call("app.focus", { id: run.entryId, explicit: true }).catch(fail).finally(() => api.close());
        },
      });
    }
    const jobs = (st.jobs || []).filter((j) => jobActive(j) || j.state === "needs-choice");
    const jobCards = jobs.map((job) => (job.state === "needs-choice"
      ? { id: "job:" + job.id, icon: "archive", sub: job.title, title: S.ccCardChoice, action: () => openPanel("downloads") }
      : { id: "job:" + job.id, icon: "archive", sub: S.ccCardInstall, title: job.title, progress: Number(job.percent) || 0, progressText: jobText(job), busy: job.state !== "running", action: () => openPanel("downloads") }));
    const dl = (st.downloads || []).find(downloadActive);
    const dlCard = dl ? { id: "dl", icon: "download", sub: S.ccCardDownload, title: dl.name, progress: dl.percent || 0, progressText: downloadText(dl), busy: !(dl.total > 0), action: () => openPanel("downloads") } : null;
    const art = st.art_job ? { id: "art", icon: "download", sub: S.ccCardArt, title: S.ccArtJob, progress: artJobPercent(st.art_job), progressText: artJobText(st.art_job), action: () => openPanel("downloads") } : null;
    // 07 11.4: “Last played” and the last opened app (E140: subline like its tab on the Home page, "Apps"
    // or “Media”); what is running right now already has its card
    const runningIds = new Set((st.running || []).map((r) => r.entryId));
    const last = extra.recent.find((e) => !runningIds.has(e.id));
    const recent = last ? { id: "recent:" + last.id, entry: last, sub: S.ccCardRecent, title: last.title, action: () => startFromCard(last) } : null;
    const media = extra.media && !runningIds.has(extra.media.id)
      ? { id: "media:" + extra.media.id, entry: extra.media, sub: (extra.media.tags || []).includes("media-row") ? S.ccCardMedia : S.ccCardApps,
        title: extra.media.title, action: () => startFromCard(extra.media) } : null;
    // Running apps and progress always; “Last played” and the last opened app only as long as there is room
    const shown = [...running, ...jobCards.slice(0, 1), dlCard, art].filter(Boolean);
    const defs = [...shown, ...[recent, media].filter(Boolean).slice(0, Math.max(0, MAX_CARDS - shown.length))];
    // Same cards: only update the progress (otherwise the focus ring flickers at every percent)
    const key = JSON.stringify(defs.map((d) => [d.id, d.title, d.sub, d.key, d.busy]));
    if (key === cardKey) {
      for (const d of defs) {
        if (d.progress === undefined) continue;
        const node = [...cards.children].find((n) => n.dataset.id === d.id);
        if (!node) continue;
        node.querySelector(".progress").style.setProperty("--p", d.progress / 100);
        node.querySelector(".cc-card-pct").textContent = d.progressText || "";
      }
      return;
    }
    cardKey = key;
    const focusedId = nav.current && cards.contains(nav.current) ? nav.current.dataset.id : null;
    const nodes = defs.map(card);
    if (nodes[0]) nodes[0].setAttribute("data-focus-default", "");
    cards.replaceChildren(...nodes);
    if (focusedId) nav.focus(nodes.find((n) => n.dataset.id === focusedId) || nodes[0] || iconEls.get("home"));
    scrollCards();
  }

  // More cards than fit side by side: shift so far that the focused one is visible (window of
  // MAX_CARDS cards; the others are narrow, only the focused one is wider)
  let firstCard = 0;
  function scrollCards() {
    const nodes = [...cards.children];
    const at = nodes.indexOf(nav.current);
    if (nodes.length <= MAX_CARDS) firstCard = 0;
    else if (at >= 0 && at < firstCard) firstCard = at;
    else if (at >= firstCard + MAX_CARDS) firstCard = at - MAX_CARDS + 1;
    firstCard = Math.min(firstCard, Math.max(0, nodes.length - MAX_CARDS));
    const step = cssPx("--cc-card-w") + cssPx("--cc-card-gap");
    if (firstCard) cards.style.setProperty("--fx-x", -(firstCard * step) + "px"); else cards.style.removeProperty("--fx-x");
  }
  cards.addEventListener("nav-focus", scrollCards);

  // Cards “Last played” and last opened app: read once on opening
  const extra = { recent: [], media: null };
  async function loadExtra() {
    try {
      const games = ((await call("lib.list", { kind: "game", filter: "recent", limit: 4 })) || {}).entries || [];
      // several candidates: what is running right now already has its own card
      extra.recent = games.filter((e) => e.last_played && e.available !== false && e.installed !== false);
      const apps = ((await call("lib.list", { kind: "app" })) || {}).entries || [];
      // Steam runs via hand-over, not as an app in the console
      const opened = apps.filter((e) => e.last_played && e.installed !== false);
      opened.sort((a, b) => (b.last_played || 0) - (a.last_played || 0));
      extra.media = opened[0] || null;
    } catch (e) { return; }
    if (closed) return;
    // On opening the focus belongs on the first card (07 3.3); if the cards came only now, and
    // nobody has pressed a key yet, it moves from the Home icon there
    const untouched = !touched && !panel && nav.current === iconEls.get("home");
    paintCards();
    if (untouched && cards.firstElementChild) nav.focus(cards.firstElementChild);
  }
  async function startFromCard(entry) {
    // While the launch is prepared (seconds) the cards repaint and the focus lands on another one: a second press would switch to
    // the app that was in front. The panel takes no input until the launch is known.
    el.inert = true;
    const started = await launchEntry(entry);
    if (started && !closed) api.close();
    else if (!closed) el.inert = false;
  }

  async function loadEntries() {
    const ids = (store.state.running || []).map((r) => r.entryId).filter((id) => !entries.has(id));
    await Promise.all(ids.map(async (id) => {
      try { entries.set(id, (await call("lib.get", { id })).entry); } catch (e) { /* without image */ }
    }));
    if (closed || !ids.length) return;
    paintCards();
    paintBar();
    if (panel && panel.refresh) panel.refresh();
  }

  // ---------------------------------------------------------------- Panels
  function closePanel(refocus = true) {
    if (!panel) return;
    const old = panel;
    panel = null;
    nav.popScope(old.scope);
    for (const u of old.unsubs) u();
    // Close animation (zoom out), mirroring the open one; the panel leaves the DOM after the transition
    old.el.classList.add("is-leave");
    old.el.inert = true;
    after("--t-menu-out", () => old.el.remove());
    el.classList.remove("has-panel");
    for (const n of iconEls.values()) n.classList.remove("is-open");
    cards.inert = false;
    if (refocus) nav.focus(iconEls.get(old.id));
    showLabel();
  }

  async function openPanel(id) {
    // The panel “Mouse mode” (mapping) belongs to the icon, but opens only with Triangle
    const def = ICONS.find((d) => d.id === id);
    if (!def || !PANELS[id]) return;
    closePanel(false);
    const ctx = { api, entries, fail, note, refresh: () => refresh() };
    const spec = PANELS[id](ctx);
    const mine = { id, el: null, list: null, scope: null, unsubs: [], refresh: null };
    let loadError = null;          // sentence from the core if the panel cannot load (e.g. building block failed)
    const list = createRowList({
      emptyText: spec.empty || S.empty,
      alwaysFocus: true,
      onSet: spec.onSet ? async (row, value) => { await spec.onSet(row, value); } : null,
      onAction: spec.onAction ? async (row) => { await spec.onAction(row); refresh(); } : null,
      onPress: spec.onPress ? (row, node) => spec.onPress(row, node) : null,
      onError: (text) => toast({ title: def.label, body: text, icon: "warn", sound: "error" }),
      onHeld: (node) => { if (mine.scope) mine.scope.last = node; },
    });
    // footer: fixed display below a few lines (mapping of mouse mode); the list is then as tall as its content
    const footer = spec.footer ? spec.footer() : null;
    if (footer) list.el.classList.add("is-auto");
    const node = h("div.cc-panel", { "data-bounds": true, dataset: { id } },
      h("div.cc-panel-title.ell", { text: def.label }),
      h("div.cc-panel-body", list.el, footer),
      spec.hints ? h("div.hints.cc-panel-hints", spec.hints.map(([glyph, text]) => hint(glyph, text))) : null);
    // Centered horizontally on the icon, limited at the edge
    const anchor = iconEls.get(id).getBoundingClientRect();
    const width = cssPx(id === "downloads" ? "--cc-panel-w-dl" : "--cc-panel-w");     // Downloads wider (long file names)
    const margin = cssPx("--cc-panel-margin");
    node.style.left = Math.max(margin, Math.min(innerWidth - margin - width, anchor.left + anchor.width / 2 - width / 2)) + "px";
    panelHost.append(node);
    el.classList.add("has-panel");
    cards.inert = true;
    iconEls.get(id).classList.add("is-open");
    label.hidden = true;
    mine.el = node;
    mine.list = list;
    const refresh = () => {
      if (panel !== mine || closed) return;
      list.setRows(loadError ? [{ id: "_error", type: "info", label: loadError, enabled: false }] : spec.rows());
    };
    mine.refresh = refresh;
    panel = mine;
    mine.scope = nav.pushScope(node, {
      name: "cc-panel:" + id,
      onBack: () => { if (spec.back && spec.back()) refresh(); else closePanel(true); },
      onPad: (button, ev) => {
        if (ev.repeat) return false;
        if (button === "l1" || button === "r1") { step(button === "r1" ? 1 : -1); return true; }
        if (button === "l2" || button === "r2") return list.page(button === "r2" ? 1 : -1);
        const row = nav.current && node.contains(nav.current) ? list.rowOf(nav.current) : null;
        return spec.onPad ? spec.onPad(button, row) === true : false;
      },
    });
    // If the panel cannot load, the sentence from the core appears as a disabled row in it (instead of an empty list)
    const reload = async () => {
      if (!spec.load) return;
      try {
        await spec.load();
        loadError = null;
      } catch (e) {
        loadError = (e && e.message) || S.errorGeneric;
        sound.play("error");
      }
      refresh();
    };
    if (spec.load) list.setLoading(); else list.setRows(spec.rows());
    nav.ensure();
    if (spec.keys) {
      mine.unsubs.push(store.subscribe(spec.keys, (state) => {
        if (spec.onState) spec.onState(state);
        if (spec.reloadOn && spec.reloadOn(state)) reload(); else refresh();
      }));
    }
    for (const event of spec.events || []) mine.unsubs.push(on(event, () => { if (panel === mine) reload(); }));
    await reload();
    nav.ensure();
  }

  // ---------------------------------------------------------------- Power
  async function openPower() {
    const node = iconEls.get("power");
    closePanel(false);
    nav.focus(node);
    node.classList.add("is-open");
    el.classList.add("has-panel");
    label.hidden = true;
    const done = await openPowerMenu({ anchor: node.getBoundingClientRect(), fail });
    if (closed) return;
    node.classList.remove("is-open");
    el.classList.remove("has-panel");
    showLabel();
    if (done) api.close();
  }

  // ---------------------------------------------------------------- Operation
  function activate(id) {
    switch (id) {
      case "home": call("app.home", {}).catch(fail).finally(() => api.close()); break;
      case "power": openPower(); break;
      // The Home page comes to the front (an app waits suspended) and opens the settings
      case "settings": call("ui.open", { screen: "settings" }).catch(fail).finally(() => api.close()); break;
      // Cross toggles immediately (like a switch); Triangle shows the mapping
      case "mouse": call("mouse.set", { on: !store.state.mouseMode }).catch(fail); break;
      default: openPanel(id);
    }
  }

  // L1/R1: icon left/right, also from the cards and from an open panel
  function step(delta) {
    const cur = nav.current && bar.contains(nav.current) ? nav.current.dataset.id : (panel ? panel.id : null);
    const at = cur ? ICONS.findIndex((d) => d.id === cur) : (delta > 0 ? -1 : ICONS.length);
    const next = ICONS[Math.max(0, Math.min(ICONS.length - 1, at + delta))];
    if (!next || next.id === cur) { sound.play("edge"); return; }
    const hadPanel = !!panel;
    closePanel(false);
    nav.focus(iconEls.get(next.id));
    sound.play("tab");
    if (hadPanel && next.panel) openPanel(next.id);
  }

  function onPad(button, ev) {
    touched = true;
    if (ev.repeat) return false;
    if (button === "l1" || button === "r1") { step(button === "r1" ? 1 : -1); return true; }
    if (button === "triangle" && nav.current && nav.current === iconEls.get("mouse")) { openPanel("mouse"); sound.play("select"); return true; }
    return false;
  }

  unsubs.push(store.subscribe(["running", "foreground", "jobs", "art_job", "store_jobs", "downloads", "notifications", "friends", "mouseMode", "volume", "network"], () => {
    paintBar(); paintCards(); loadEntries(); showLabel();
  }));
  unsubs.push(on("app.changed", () => loadEntries()));
  paintBar();
  paintCards();
  loadEntries();
  loadExtra();

  return {
    el, onPad,
    onOpen() {
      // Focus: first card, otherwise the bar; with params.section (from the core, e.g. "power" for the
      // power button) or params.panel straight to a panel or the power menu
      // params.chatWith {id, name}: from the core (a game asked to chat with a friend): the Friends panel opens in that conversation
      if (params.chatWith && params.chatWith.id) {
        const keep = { kind: "chat", friend: { ...params.chatWith } };
        resume.friends = keep;
        setTimeout(() => { if (resume.friends === keep) resume.friends = null; }, 4000);
      }
      const wanted = params.section || params.panel || (resume.friends ? "friends" : "");
      if (wanted && iconEls.has(wanted)) { nav.focus(iconEls.get(wanted)); activate(wanted); }
      // Opened by the power button: the second press switches off (even without a pad). This should be visible.
      if (params.byPowerKey) toast({ title: S.powerKeyTitle, body: S.powerKeyHint, icon: "power", sound: false });
      showLabel();
    },
    destroy() {
      closed = true;
      for (const u of unsubs) u();
      if (panel) for (const u of panel.unsubs) u();
      status.destroy();
    },
  };
}
