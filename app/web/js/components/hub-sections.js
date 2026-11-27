// Sections below the hub (E123): "About the game" (short description, facts, Steam images) and
// "News" (official announcements and patch notes) for games with a Steam page (game.info, game.news).
// Loaded only when the hub is open (open(): focus in the hub or game page), never while paging through the row.
// Without data (no Steam match, no network, test mode) the space stays empty.
//
// More sections attach with add({el, setEntry(entry), load(entry, current), always?}): el carries
// the class hub-sec and is hidden while there is nothing to show; load returns a promise, current() says
// whether the entry is still the same. Focusable things inside are reached like here (Down from the main button), the hub
// moves up far enough that the section stands below the header (deepTo).
// E124: "Trophies" (components/trophies.js) is the first section. always: true (E126, widget bar of Home)
// loads for every entry, also for apps and system tiles, and stays when switching.
// The cards below the hub (hub-cards.js, E125) show the same announcement or description: showNews, showAbout.
// The hub itself carries the "Description" button to the right of "…" (2026-10-28: below the images it stood too close
// to them); onAbout(steam or null) tells it whether there is a long description.
import { h, cssPx, ensureStyle } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { S, fmt, whenText } from "../core/strings.js";
import { confirm, dialog, imageViewer, messageDialog, scrollTextDialog } from "./dialog.js";
import { gameInfo, gameNews, wantsInfo } from "./gameinfo.js";
import { trophySection } from "./trophies.js";

// Announcement in the console browser; if something else is in front, the page asks as at any start
async function openNews(entry, item) {
  try {
    let r = await call("game.openNews", { id: entry.id, gid: item.gid });
    if (r && r.needsConfirm === "close-other") {
      const other = r.other || {};
      const yes = await confirm({ title: fmt(S.startOtherTitle, { title: S.stBrowserApp }),
        text: fmt(S.startOtherText, { other: other.title || S.unknown }), ok: S.start });
      if (!yes) return;
      r = await call("game.openNews", { id: entry.id, gid: item.gid, closeOther: true });
    }
    if (r && r.ok === false) messageDialog({ title: S.hiNews, text: r.message || S.errorGeneric });
  } catch (e) {
    messageDialog({ title: S.hiNews, text: (e && e.message) || S.errorGeneric });
  }
}

// ---------------------------------------------------------------- About the game
function aboutSection(onAbout) {
  const short = h("div.st-short.hub-about-text");
  const facts = h("div.st-facts.hub-facts");
  const track = h("div.hub-shots-track");
  // No focus group of its own: the hub is one; a group inside it sent Down from the images back to
  // the hub's last focused button (nav.js: "to where they were last left")
  const shots = h("div.hub-shots", track);
  const el = h("div.hub-sec.hub-about", { hidden: true }, h("div.hub-sec-title", { text: S.hiAbout }), short, facts, shots);
  let steam = null;
  let first = 0;                  // first visible image of the row

  function factRows(d) {
    const f = S.stFacts;
    return [
      [d.coming_soon ? f.release : S.hiReleased, d.release || ""],
      [f.developer, (d.developers || []).join(", ")],
      [S.hiPublisher, (d.publishers || []).join(", ")],
      [f.genre, (d.genres || []).join(", ")],
      [f.metacritic, d.metacritic ? String(d.metacritic) : ""],
    ].filter(([, v]) => v);
  }

  function render(d) {
    steam = d;
    first = 0;
    track.style.removeProperty("--fx-x");
    short.textContent = d.short || "";
    short.hidden = !d.short;
    facts.replaceChildren(...factRows(d).map(([k, v]) => h("div.st-fact", h("span", { text: k }), h("b.ell", { text: v }))));
    facts.hidden = !facts.childElementCount;
    const list = d.screenshots || [];
    track.replaceChildren(...list.map((s, i) => h("div.st-shot.hub-shot", { "data-focus": true, dataset: { i } },
      h("img", { alt: "", src: s.thumb, decoding: "async", loading: "lazy" }))));
    shots.hidden = !list.length;
    onAbout(d.about && d.about.length > (d.short || "").length + 40 ? d : null);
    el.hidden = short.hidden && facts.hidden && shots.hidden;
  }

  // More than four images: shift far enough that the focused one is visible
  track.addEventListener("nav-focus", (e) => {
    const t = e.target.closest(".hub-shot");
    if (!t) return;
    const i = Number(t.dataset.i) || 0;
    const visible = 4;
    if (i < first) first = i;
    else if (i > first + visible - 1) first = i - visible + 1;
    const step = cssPx("--st-shot-w") + cssPx("--st-gap-s");
    if (first) track.style.setProperty("--fx-x", -(first * step) + "px"); else track.style.removeProperty("--fx-x");
  });
  track.addEventListener("press", (e) => {
    const t = e.target.closest(".hub-shot");
    const list = (steam && steam.screenshots) || [];
    if (!t || !list.length) return;
    imageViewer({ fill: true, count: list.length, start: Number(t.dataset.i) || 0, src: (i) => list[i].full,
      caption: (i) => fmt(S.stImageOf, { n: i + 1, total: list.length }) });
  });
  return {
    el,
    setEntry() { steam = null; el.hidden = true; track.replaceChildren(); onAbout(null); },
    async load(entry, current) {
      const r = await gameInfo(entry.id);
      if (!current()) return;
      if (r && r.ok && r.steam) render(r.steam); else { el.hidden = true; onAbout(null); }
    },
  };
}

// ---------------------------------------------------------------- Neuigkeiten
function newsSection() {
  const grid = h("div.hub-news");
  const el = h("div.hub-sec.hub-newsbox", { hidden: true }, h("div.hub-sec-title", { text: S.hiNews }), grid);
  let entry = null;
  let items = [];

  function card(n, i) {
    return h("div.hub-card.hub-news-card", { "data-focus": true, dataset: { i } },
      h("div.hub-card-label.ell", { text: line(n) }), h("div.hub-news-title.clamp2", { text: n.title }));
  }

  // Cross: the text of the announcement, from there "Open in browser"
  grid.addEventListener("press", (e) => {
    const t = e.target.closest(".hub-news-card");
    const n = t ? items[Number(t.dataset.i) || 0] : null;
    if (n && entry) showNews(entry, n);
  });

  return {
    el,
    setEntry(next) { entry = next; items = []; el.hidden = true; grid.replaceChildren(); },
    async load(target, current) {
      const r = await gameNews(target.id);
      if (!current()) return;
      const news = r && r.ok && r.steam ? r.steam.news : null;
      items = Array.isArray(news) ? news.slice(0, 6) : [];
      grid.replaceChildren(...items.map(card));
      el.hidden = !items.length;
    },
  };
}

// The long description (button "Description", card "About the game")
export function showAbout(steam) {
  if (!steam || !steam.about) return;
  const text = h("div.st-about", { text: steam.about });
  scrollTextDialog({ title: steam.title || S.hiAbout, box: h("div.st-about-box", text), body: text });
}

const newsSource = (n) => (n.patch ? S.hiNewsPatch : S.hiNewsSteam);
const line = (n) => [whenText(n.date), newsSource(n)].filter(Boolean).join(" · ");

// Cross on an announcement ("News" section, "News" card): its text, from there "Open in browser"
export async function showNews(entry, n) {
  if (!entry || !n) return;
  const choice = await dialog({ title: n.title, text: n.text || S.hiNewsNoText, detail: line(n), wide: true,
    buttons: [{ id: "close", label: S.close }, { id: "open", label: S.hiNewsOpen }], initial: "open" });
  if (choice === "open") openNews(entry, n);
}

// ---------------------------------------------------------------- Framework
// hubEl: the hub (.hub); deepTo sets its shift (--fx-y) while the focus lies in a section.
// onAbout(steam or null): is there a long description for the entry (button "Description" in the hub)?
export function createHubSections(hubEl, { onAbout = () => {} } = {}) {
  ensureStyle("hub-info");             // eigene Gestaltung (css/hub-info.css)
  const el = h("div.hub-extra", { hidden: true });
  const sections = [];
  let entry = null;
  let serial = 0;
  let opened = false;

  function refresh() { el.hidden = !sections.some((s) => !s.el.hidden); }

  function add(section) {
    sections.push(section);
    el.append(section.el);
    if (entry) section.setEntry(entry);
    if (opened && (section.always || wantsInfo(entry))) load(section);
    refresh();
  }

  function load(section) {
    const mine = serial;
    const current = () => mine === serial;
    Promise.resolve().then(() => section.load(entry, current)).catch((e) => {
      console.error("Abschnitt im Hub: " + (e && e.stack || e));
    }).then(() => { if (current()) refresh(); });
  }

  function setEntry(next) {
    if (entry && next && entry.id === next.id) { entry = next; return; }
    entry = next || null;
    serial += 1;
    opened = false;
    undeep();
    for (const s of sections) s.setEntry(entry);
    refresh();
  }

  // Hub open (focus in it, game page): load now, once per entry. Without Steam data only the sections for
  // every entry (always)
  function open() {
    if (opened || !entry) return;
    opened = true;
    const game = wantsInfo(entry);
    for (const s of sections) if (game || s.always) load(s);
  }

  function undeep() {
    hubEl.classList.remove("is-deep");
    hubEl.style.removeProperty("--fx-y");
    for (const s of sections) s.el.classList.remove("is-past");
  }

  // Move the section below the header (image and title top left); if the focused element then sticks out at the bottom of the
  // screen, move further so that it is fully visible. offsetTop counts without the running shift.
  function deepTo(target) {
    const sec = target.closest(".hub-sec");
    if (!sec) return;
    const head = cssPx("--mini-pos") + cssPx("--mini-size") + cssPx("--section-mt");
    const top = hubEl.offsetTop + el.offsetTop + sec.offsetTop;
    let shift = head - top;
    const inner = target.getBoundingClientRect().bottom - sec.getBoundingClientRect().top;
    const room = innerHeight - cssPx("--section-mt");
    if (head + inner > room) shift -= head + inner - room;
    hubEl.classList.add("is-deep");
    hubEl.style.setProperty("--fx-y", Math.round(shift) + "px");
    // Sections above step back: otherwise they would lie over the header (image and title top left)
    let past = true;
    for (const s of sections) {
      if (s.el === sec) past = false;
      s.el.classList.toggle("is-past", past);
    }
  }

  el.addEventListener("nav-focus", (e) => deepTo(e.target));
  el.addEventListener("nav-blur", (e) => {
    const to = e.detail && e.detail.to;
    if (!to || !el.contains(to)) undeep();
  });

  add(trophySection());           // E124
  add(aboutSection(onAbout));
  add(newsSection());
  return { el, add, setEntry, open, undeep, get sections() { return sections; } };
}
