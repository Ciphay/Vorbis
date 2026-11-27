// Hub of an entry (07 section 2.4): logo or title, subline, hint, main button, "…",
// info marks on the right, cards. On the Home page it is a preview below the row and moves up
// as soon as the focus moves into it; the library shows it as its own screen.
// E123: below it sections (“About the game”, “News”; hub-sections.js, more via
// hub.sections.add) and behind them the Steam trailer along with the game music (trailer.js). Both know only the entry
// of the hub. Below logo or title is the short description from Steam in one line; the cards are
// filled by lib.get and further sources (addCardSource).
// E125: The cards are useful ones (hub-cards.js: trophies, screenshots, news, About the game), up to four,
// selectable, with image or progress line; without any of them the technical ones from lib.get remain ("…" › Informationen
// always shows them).
// E127: Position and size of the logo per game (option logo), adjusted via entry-actions.adjustLogo with live preview.
import { h, icon, clear, decoded, skelDelay } from "../core/dom.js";
import { nav } from "../core/nav.js";
import { S, fmt, playtimeText, whenText } from "../core/strings.js";
import { store } from "../core/store.js";
import { artBox, updateArt, badge, marks, stateOf } from "./art.js";
import { mainLabel, canStart, isRunning } from "./entry-actions.js";
import { installJobFor, installPercent, installText } from "./install-progress.js";
import { createHubSections, showAbout } from "./hub-sections.js";
import { gameInfo, wantsInfo } from "./gameinfo.js";
import { messageDialog } from "./dialog.js";
import { createTrailer } from "./trailer.js";
import { CARD_SOURCES } from "./hub-cards.js";

function subLine(entry) {
  if (entry.system || entry.kind === "app") return entry.note || "";
  const time = playtimeText(entry.playtime);
  // No date of the last play (Aurelia does not report one) but time on the account: show the total, not "Never played"
  if (!entry.last_played) return time ? fmt(S.playedTotal, { time }) : S.neverPlayed;
  return time ? fmt(S.lastPlayedTime, { when: whenText(entry.last_played), time }) : fmt(S.lastPlayed, { when: whenText(entry.last_played) });
}

function chip(symbol, label, value, cls) {
  return h("div.chip" + (cls ? "." + cls : ""), icon(symbol), h("span", { text: label }), value ? h("b", { text: value }) : null);
}

// Info marks on the right: VR, HDR, FSR 4, play time, this week (E99: seconds of the current week
// from lib.get week). globals: switches for all games (E41)
// States (“Running”, “Not installed”, “Not available”) already appear as a mark on the title and
// on the main button; a third statement here would say nothing new (Kodi finding: the same word four times)
function chips(entry, globals, week) {
  if (entry.system || entry.kind !== "game") return [];
  const tags = entry.tags || [];
  const opts = entry.options || {};
  const out = [];
  if (tags.includes("vr")) out.push(chip("eye", S.markVr));
  if (tags.includes("hdr")) out.push(chip("hdr", S.chipHdr, opts.hdr === "off" || (globals && globals.hdr === false) || !store.state.hdr.enabled ? S.off : S.on));
  if (tags.includes("fsr4") || tags.includes("fsr4-upgrade")) {
    const off = opts.fsr4 === "off" || (globals && globals.fsr4 === false);
    out.push(chip("speed", S.chipFsr, off ? S.off : tags.includes("fsr4") ? S.chipFsrAvailable : S.chipFsrUpgrade));
  }
  const time = playtimeText(entry.playtime);
  if (time) out.push(chip("clock", S.played, time));
  const thisWeek = playtimeText(week);
  if (thisWeek) out.push(chip("play", S.hubWeek, thisWeek));
  return out;
}

// Secondary button next to the main button (07 2.4, 11.2, 11.3): if the game runs, “Close game”; for the
// app "Desktop" the switch of the whole session to desktop mode. Otherwise none.
function secondOf(entry) {
  if (!entry || entry.system) return null;
  if (isRunning(entry) && !store.isClosing(entry.id)) return { kind: "close", label: entry.kind === "game" ? S.menuCloseGame : S.menuClose };
  if (entry.id === "app:desktop") return { kind: "desktop-mode", label: S.hubDesktopMode };
  return null;
}

// handlers: onMain(entry), onMore(entry), onSecond(entry, kind) with kind "close" | "desktop-mode"
const STORE_ID = "sys:store";
// Short description and further cards only once the selection has rested that long (Home: fast scrolling asks for nothing)
const REST_MS = 800;
const MAX_CARDS = 3;
const MAX_USEFUL = 4;             // E125: four useful cards fit more narrowly into the same width (--card-w-4)
const CARD_WAIT_MS = 3000;        // the technical cards wait this long for the useful ones (network, core)

export function createHub(handlers = {}) {
  const logo = h("div.hub-logo");
  // E123: one line of short description (Steam short_description), only with Steam data
  const tagline = h("div.hub-tagline.ell", { hidden: true });
  const sub = h("div.hub-sub.ell");
  const note = h("div.hub-note.ell", { hidden: true });
  const progFill = h("i");
  const progText = h("span.hub-prog-text");
  const prog = h("div.hub-prog", { hidden: true }, h("div.progress", progFill), progText);
  const mainLabelEl = h("span.btn-label");
  const main = h("div.btn.hub-main", { "data-focus": true }, mainLabelEl);
  const secondLabel = h("span.btn-label");
  const second = h("div.btn.is-secondary.hub-second", { "data-focus": true, hidden: true }, secondLabel);
  // Right of the "…" is the end (edge tone): by position the gear would otherwise sit at the top right "right". If there is a long
  // description (Steam data, hub-sections.js), “Description” follows, then that is the end
  const more = h("div.btn.is-secondary.is-round.hub-more", { "data-focus": true, "data-nav-right": "none" }, icon("more"));
  const about = h("div.btn.is-secondary.hub-about-btn", { "data-focus": true, "data-nav-right": "none", hidden: true },
    icon("info"), h("span.btn-label", { text: S.stMore }));
  const actions = h("div.hub-actions", main, second, more, about);
  const chipBox = h("div.hub-chips");
  const cards = h("div.hub-cards");
  // Store tile (wish 2026-10-21: "more info than just Open"): selectable cards with image
  // (Free at Epic, deals) instead of the info cards; cross opens the page of the game
  const storeBox = h("div.hub-cards.hub-store", { hidden: true });
  let storeCards = [];
  const el = h("div.hub", { "data-focus-group": true }, logo, tagline, sub, note, prog, actions, chipBox, cards, storeBox);
  // E123: sections below the cards (loaded as soon as the hub is open) and the trailer behind them
  let aboutSteam = null;
  // The "Description" button is there for every game, from the first moment (it used to appear only once the long description had been
  // loaded, which was only the first time): pressing it shows the description, loading it if it is not in yet
  function syncAbout() {
    const on = wantsInfo(entry);
    about.hidden = !on;
    if (on) more.removeAttribute("data-nav-right"); else more.setAttribute("data-nav-right", "none");
    requestAnimationFrame(fitChips);  // comes after the marks: front ones step back instead of being covered
  }
  const sections = createHubSections(el, { onAbout: (steam) => { aboutSteam = steam; } });
  el.append(sections.el);
  const trailer = createTrailer(el);
  el.addEventListener("nav-focus", () => sections.open());
  // Head of the entry when the hub is open: mini image, mark, title (07 state B)
  const miniArt = h("div.mini-art");
  const miniTitle = h("div.mini-title");
  const mini = h("div.mini", miniArt, miniTitle);
  let entry = null;
  let detail = null;
  let logoSrc = null;
  let restTimer = null;
  let rested = "";                // entry for which short description and card sources have already been asked
  // Cards from further sources (for the rebuild of the hub cards per E123): fn(entry) -> Promise<[{label, value,
  // order?}]> or list. Sorted by order (the cards from lib.get have 50, 51, 52; without order 100), up to
  // MAX_CARDS remain. Asked once per entry after the rest time (game page: immediately, open()).
  const cardSources = [...CARD_SOURCES];
  let extraCards = [];
  let cardsPending = 0;           // E125: sources of the entry that have not answered yet
  let cardsWaited = false;        // CARD_WAIT_MS is over: then what is there counts
  let cardsTimer = null;
  let cardSerial = 0;             // renewed per entry change: late answers from an earlier visit do not count

  main.addEventListener("press", () => { if (entry && handlers.onMain) handlers.onMain(entry); });
  more.addEventListener("press", () => { if (entry && handlers.onMore) handlers.onMore(entry); });
  about.addEventListener("press", async () => {
    const mine = entry;
    let steam = aboutSteam;
    if (!steam && mine) {
      const r = await gameInfo(mine.id);
      steam = r && r.ok && r.steam ? r.steam : null;
    }
    const text = steam && (steam.about || steam.short);
    if (text) showAbout({ ...steam, about: text });
    else if (mine) messageDialog({ title: mine.title, text: S.hiNoAbout });
  });
  second.addEventListener("press", () => {
    const def = secondOf(entry);
    if (def && handlers.onSecond) handlers.onSecond(entry, def.kind);
  });

  function titleText() {
    const node = h("div.hub-title", { text: entry.title });
    requestAnimationFrame(() => fitTitle(node));
    return node;
  }

  // Size of the title by the measured width, not by the number of characters: large if it fits into
  // one line, otherwise medium on two lines, otherwise small (before, the shorter "Spiel
  // installieren" was set smaller than "Spielebibliothek")
  function fitTitle(node) {
    if (!node.isConnected || !node.clientWidth) return;
    const fits = () => node.scrollWidth <= node.clientWidth + 1 && node.scrollHeight <= node.clientHeight + 1;
    node.classList.remove("is-m", "is-s");
    if (fits()) return;
    node.classList.add("is-m");
    if (fits()) return;
    node.classList.replace("is-m", "is-s");
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { const t = logo.querySelector(".hub-title"); if (t) fitTitle(t); });

  // Info marks and buttons are at the same height (07 2.4): if the space is not enough (secondary button,
  // long play time), the front marks step back instead of covering buttons
  function fitChips() {
    const a = actions.getBoundingClientRect();
    if (!a.width) return;
    const gap = parseFloat(getComputedStyle(chipBox).columnGap) || 0;
    for (const c of chipBox.children) c.hidden = false;
    for (const c of chipBox.children) {
      if (chipBox.getBoundingClientRect().left >= a.right + gap) break;
      c.hidden = true;
    }
  }

  // E127: Position and size of the logo per game (option logo {x, y, s}, entry-actions.adjustLogo). The box stays,
  // home.css only moves and scales the image inside it. While adjusting, the preview applies (event
  // couch-logo-preview), after saving the new value, until the entry brings it along itself.
  let logoPreview = null;
  function placeLogo() {
    const saved = entry && entry.options && entry.options.logo;
    const v = logoPreview || (saved && typeof saved === "object" ? saved : {});
    const n = (x, d) => (typeof x === "number" && Number.isFinite(x) ? x : d);
    logo.style.setProperty("--logo-x", String(n(v.x, 0)));
    logo.style.setProperty("--logo-y", String(n(v.y, 0)));
    logo.style.setProperty("--logo-s", String(n(v.s, 1)));
  }
  const onLogoPreview = (e) => {
    const d = (e && e.detail) || {};
    if (!entry || d.id !== entry.id) return;
    if (d.saved) entry = { ...entry, options: { ...(entry.options || {}), logo: d.value || {} } };
    logoPreview = d.saved ? null : d.value || null;
    placeLogo();
  };
  document.addEventListener("couch-logo-preview", onLogoPreview);

  // Logo or title as text. The logo replaces the title only once it is decoded.
  async function renderLogo() {
    placeLogo();
    const art = entry.art || {};
    const src = art.logo || "";
    // If the background already carries the lettering in the image (core field), nothing appears twice here;
    // with its own logo image the logo stays visible anyway (wish: logo also with such backgrounds)
    el.classList.toggle("is-titled", !!art.hero_titled && !src);
    const sameEntry = logo.dataset.id === entry.id;
    if (src === logoSrc && logo.firstChild && sameEntry) {
      // Renamed (E90): set the title as text anew; a logo image stays
      if (!src && logo.dataset.title !== entry.title) { clear(logo); logo.append(titleText()); logo.dataset.title = entry.title; }
      return;
    }
    logo.dataset.id = entry.id;
    logo.dataset.title = entry.title;
    logoSrc = src;
    if (!sameEntry || !src) { clear(logo); logo.append(titleText()); }
    if (!src) return;
    const img = h("img", { alt: entry.title, decoding: "async" });
    img.src = src;
    const want = entry.id;
    if (await decoded(img) && entry && entry.id === want && logoSrc === src) { clear(logo); logo.append(img); }
  }

  function renderInstall() {
    const job = entry ? installJobFor(entry) : null;
    prog.hidden = !job;
    el.classList.toggle("is-installing", !!job);
    if (job) {
      progFill.style.setProperty("--p", String(installPercent(job) / 100));
      progText.textContent = installText(job);
    }
  }
  store.subscribe(["store_jobs"], () => { if (entry) renderState(); });

  function renderState() {
    if (!entry) return;
    renderInstall();
    mainLabelEl.textContent = entry.mainLabel || mainLabel(entry);
    const ok = entry.system ? true : canStart(entry);
    main.classList.toggle("is-off", !ok);
    if (ok) main.removeAttribute("data-disabled"); else main.setAttribute("data-disabled", "");
    main.classList.toggle("is-running", isRunning(entry));
    more.hidden = !!entry.system;
    const def = secondOf(entry);
    // If the focused secondary button (“Close game”) disappears, the focus in the hub stays on the
    // main button; otherwise it fell back to the tile and the hub folded shut
    const lost = !def && nav.current === second;
    second.hidden = !def;
    secondLabel.textContent = def ? def.label : "";
    if (lost) nav.focus(main);
    // Apps and system tiles: one sentence of description. Games: last played, below it the hint from the core.
    // Not reachable: the hint says what to do (like the launch error of the core)
    const text = (detail && detail.note) || "";
    const plain = entry.system || entry.kind === "app";
    sub.textContent = plain ? (text || subLine(entry)) : subLine(entry);
    note.textContent = plain ? "" : stateOf(entry) === "unavailable" ? S.unavailableNote : text;
    note.hidden = !note.textContent;
    el.classList.toggle("has-note", !note.hidden);
    showTagline();
    chipBox.replaceChildren(...chips(entry, detail && detail.globals, detail && detail.week));
    requestAnimationFrame(fitChips);
    miniTitle.replaceChildren(...[badge(entry.badge), h("span.ell", { text: entry.title }), ...marks(entry)].filter(Boolean));
  }

  function storeCard(c) {
    const img = h("img", { alt: "", decoding: "async" });
    img.src = c.image;
    const node = h("div.hub-sc", { "data-focus": true, "data-nav-up": "#row-current" }, img,
      h("div.hub-sc-text", h("div.hub-sc-label.ell", { text: c.label || "" }), h("div.hub-sc-title.ell", { text: c.title || "" }),
        h("div.hub-sc-value.ell", { text: c.value || "" })));
    node.addEventListener("press", () => { if (handlers.onStoreCard) handlers.onStoreCard(c); });
    return node;
  }

  function setStoreCards(list) {
    storeCards = (list || []).filter((c) => c && c.id && c.image).slice(0, 4);
    storeBox.replaceChildren(...storeCards.map(storeCard));
    showStore();
  }

  // Cards above “Open” (wish 2026-10-21): Up from “Open” leads to the cards, up from
  // a card into the tile row; without cards what the Home set applies again
  let mainUp = null;
  function showStore() {
    const on = !!(entry && entry.id === STORE_ID && storeCards.length);
    storeBox.hidden = !on;
    el.classList.toggle("is-store", on);
    if (mainUp === null) mainUp = main.getAttribute("data-nav-up") || "";
    if (on) main.setAttribute("data-nav-up", ".hub-store > .hub-sc");
    else if (mainUp) main.setAttribute("data-nav-up", mainUp); else main.removeAttribute("data-nav-up");
  }

  // Short description: only without a hint from the core (that one is more important; three lines do not fit above the buttons)
  // The short description under the logo is not shown any more (the long one is behind the "Description" button)
  function showTagline() {
    tagline.hidden = true;
    el.classList.remove("has-tagline");
  }

  // E125: Useful cards (order < 50) replace the technical ones from lib.get; if they are missing entirely, the technical ones remain.
  // As long as the sources of a game are still asking (at most CARD_WAIT_MS after the rest time), nothing is shown: otherwise
  // the technical ones would appear first and then jump around.
  function waitingCards() {
    return !!entry && wantsInfo(entry) && !cardsWaited && (rested !== entry.id || cardsPending > 0);
  }

  function cardNode(c) {
    const node = h("div.hub-card" + (c.image ? ".has-img" : ""), { "data-focus": typeof c.press === "function",
      dataset: { kind: c.kind || "" } },
    c.image ? h("img.hub-card-img", { alt: "", decoding: "async", src: c.image }) : null,
    h("div.hub-card-label.ell", { text: c.label }),
    h("div.hub-card-value" + (c.clamp ? ".clamp2" : ".ell"), { text: c.value || "" }),
    c.sub ? h("div.hub-card-sub.ell", { text: c.sub }) : null,
    c.extra || null,
    typeof c.progress === "number" ? h("div.hub-card-line", h("i", { style: { "--p": String(Math.max(0, Math.min(1, c.progress))) } })) : null);
    if (typeof c.press === "function") node.addEventListener("press", () => c.press());
    return node;
  }

  // Placeholder while the cards are still asking: three cards with bars (css/home.css .hub-card.is-skel)
  function skeletonCards() {
    return [0, 1, 2].map((i) => h("div.hub-card.is-skel", { "aria-hidden": "true" },
      h("span.skel-bar", { style: "--skel-delay:" + skelDelay(i * 120) }), h("span.skel-bar", { style: "--skel-delay:" + skelDelay(i * 120) })));
  }

  function renderCards() {
    const byOrder = (a, b) => (a.order ?? 100) - (b.order ?? 100);
    let all = [];
    // The useful ones also only once all sources have answered: otherwise trophies and photos stood there wide first
    // and rearranged as soon as news and infos from the network arrived
    if (waitingCards()) {
      cards.classList.remove("is-four");
      // Keep the placeholders that are already there: replacing them restarts their pulse on every refresh
      if (cards.querySelectorAll(".hub-card.is-skel").length !== 3 || cards.children.length !== 3) cards.replaceChildren(...skeletonCards());
      return;
    }
    else if (extraCards.some((c) => (c.order ?? 100) < 50)) all = [...extraCards].sort(byOrder).slice(0, MAX_USEFUL);
    else {
      const base = ((detail && detail.info) || []).slice(0, 3).map((it, i) => ({ ...it, order: 50 + i }));
      all = [...base, ...extraCards].sort(byOrder).slice(0, MAX_CARDS);
    }
    // If the focus was on a card, it stays on the same kind (otherwise on the main button)
    const held = nav.current && cards.contains(nav.current) ? nav.current.dataset.kind : null;
    cards.classList.toggle("is-four", all.length > MAX_CARDS);
    // Placeholders fade out, the real cards in (css/base.css)
    const leaving = [...cards.querySelectorAll(".hub-card.is-skel")];
    const fresh = all.map(cardNode);
    if (leaving.length && fresh.length) {
      leaving.forEach((n) => { n.style.left = n.offsetLeft + "px"; });
      fresh.forEach((n, i) => {
        n.style.setProperty("--rv-delay", i * 70 + "ms");
        n.classList.add("is-reveal");
        n.addEventListener("animationend", () => n.classList.remove("is-reveal"), { once: true });
      });
    }
    cards.replaceChildren(...fresh);
    if (leaving.length && fresh.length) {
      for (const n of leaving) {
        n.classList.add("is-skel-leaving");
        cards.append(n);
        n.addEventListener("animationend", () => n.remove(), { once: true });
      }
    }
    if (held !== null) {
      const again = [...cards.children].find((n) => n.dataset.kind === held && n.hasAttribute("data-focus"));
      if (!(again && nav.focus(again))) nav.focus(main);
    }
  }

  // After the rest time: short description (game.info, cached for a day in the core) and card sources
  function rest() {
    if (!entry || rested === entry.id) return;
    const want = entry;
    rested = want.id;
    if (wantsInfo(want)) gameInfo(want.id);           // warms the answer for the Description button and the sections
    cardsPending = cardSources.length;
    clearTimeout(cardsTimer);
    cardsTimer = setTimeout(() => { if (entry && entry.id === want.id) { cardsWaited = true; renderCards(); } }, CARD_WAIT_MS);
    for (const source of cardSources) ask(source, want);
    if (!cardSources.length) renderCards();
  }

  function ask(source, want) {
    const mine = cardSerial;
    const current = () => mine === cardSerial && entry && entry.id === want.id;
    Promise.resolve().then(() => source(want)).then((list) => {
      if (!current() || !Array.isArray(list)) return;
      extraCards = [...extraCards, ...list.filter((c) => c && c.label)];
    }).catch((e) => console.error("Card source in hub: " + (e && e.stack || e))).then(() => {
      if (!current()) return;
      cardsPending = Math.max(0, cardsPending - 1);
      renderCards();
    });
  }

  function setEntry(next) {
    const changed = !entry || !next || entry.id !== next.id;
    entry = next;
    if (!entry) { syncAbout(); return; }
    if (changed) {
      logoPreview = null;           // E127: a preview applies only to its own entry
      detail = null;
      extraCards = [];
      cardsPending = 0;
      cardsWaited = false;
      cardSerial += 1;
      rested = "";                  // otherwise rest() would never ask again after A → B → A (B not rested)
      clearTimeout(cardsTimer);
      if (wantsInfo(entry)) cards.replaceChildren(...skeletonCards()); else cards.replaceChildren();
      miniArt.replaceChildren(artBox(entry, { withTitle: false }));
      tagline.classList.remove("is-skel");
      tagline.textContent = "";
      clearTimeout(restTimer);
      restTimer = setTimeout(rest, REST_MS);
    } else updateArt(miniArt.firstChild, entry);
    renderLogo();
    renderState();
    syncAbout();
    showStore();
    sections.setEntry(entry);
    trailer.setEntry(entry);
  }

  // From lib.get: cards (the first three items), hint line, global switches. Marks and cards
  // come from the same answer (after a change in the game settings they did not match)
  function setDetail(next) {
    if (!next || !entry || !next.entry || next.entry.id !== entry.id) return;
    detail = next;
    entry = { ...entry, ...next.entry, mainLabel: entry.mainLabel, running: entry.running || next.entry.running };
    placeLogo();                    // E127: fresh option logo from lib.get
    renderCards();
    renderState();
  }

  return { el, mini, main, second, more, setEntry, setDetail, setStoreCards, refresh: renderState, get entry() { return entry; },
    // first card of the store tile, if it is visible (down from the tile row lands there)
    get firstStoreCard() { return storeBox.hidden ? null : storeBox.firstElementChild; },
    // E123: load sections (game page right away, Home as soon as the focus is in the hub), attach more, trailer
    open: () => { clearTimeout(restTimer); rest(); sections.open(); }, sections, trailer,
    addCardSource(fn) { cardSources.push(fn); if (entry && rested === entry.id) ask(fn, entry); },
    destroy() { clearTimeout(restTimer); clearTimeout(cardsTimer); trailer.destroy(); document.removeEventListener("couch-logo-preview", onLogoPreview); } };
}
