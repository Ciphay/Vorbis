// Page of a game in the store (blueprint E68): large image, price, main button (Install, Play,
// Buy, Log in), facts (release, developer, Steam Deck, ProtonDB, Metacritic …), images
// and description. Buy opens the shop page in the Vorbis OS browser (never the Steam client);
// Install downloads via Steam invisibly in the background, the progress is shown on the button.
// E132: Steam games show their trailer: when resting on the
// page, it plays muted in the header image (components/trailer.js, same abort rules as in the hub); in "Images" there are
// "Trailer" tiles in front (one per trailer), cross plays it large with sound (components/media-viewer.js), left/right
// pages through trailers and images. Store games are not installed: only ever streamed, nothing on disk.
import { h, icon, cssPx, ensureStyle } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { confirm, dialog, imageViewer, messageDialog, scrollTextDialog } from "../components/dialog.js";
import { toast } from "../components/toast.js";
import { activateEntry, installSteamGame } from "../components/entry-actions.js";
import { storeTrailer, storeTrailers } from "../components/gameinfo.js";
import { mediaViewer } from "../components/media-viewer.js";
import { createTrailer } from "../components/trailer.js";

// Vorbis OS browser with an address (Buy, Log in). If something else is in front, the page
// asks as at every launch whether it may be closed.
export async function openStoreUrl(method, params) {
  try {
    let r = await call(method, params);
    if (r && r.needsConfirm === "close-other") {
      const other = r.other || {};
      const yes = await confirm({ title: fmt(S.startOtherTitle, { title: S.stBrowserApp }),
        text: fmt(S.startOtherText, { other: other.title || S.unknown }), ok: S.start });
      if (!yes) return null;
      r = await call(method, { ...params, closeOther: true });
    }
    if (r && r.ok === false) messageDialog({ title: S.stTitle, text: r.message || S.errorGeneric });
    return r;
  } catch (e) {
    messageDialog({ title: S.stTitle, text: (e && e.message) || S.errorGeneric });
    return null;
  }
}

// Names of the shops. Also for store.js.
export const STORE_NAMES = { ...S.stStores };

// Log in in the browser. Result like openStoreUrl (null: cancelled)
export async function storeLogin(storeId) {
  const r = await openStoreUrl("store.login", { store: storeId });
  if (r && r.ok) toast({ title: fmt(S.stLoginStore, { store: STORE_NAMES[storeId] }), body: loginHint(storeId), icon: "info" });
  return r;
}

// Release date: some answers deliver "2020-10-23", Steam already "9 Dec 2020" (that is how everyone shows it)
function dateText(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ""));
  if (!m) return value;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])).toLocaleDateString(S.locale, { day: "numeric", month: "short", year: "numeric" });
}

export function loginHint() {
  return S.stLoginHint;
}

function factRows(d, storeId) {
  const f = S.stFacts;
  return [
    [f.release, dateText(d.release)],
    [f.developer, (d.developers || []).join(", ")],
    [f.genre, (d.genres || []).join(", ")],
    [f.deck, S.stDeck[d.deck] || ""],
    [f.protondb, S.stProton[d.protondb] || ""],
    [f.metacritic, d.metacritic ? String(d.metacritic) : ""],
    [f.controller, S.stController[d.controller] || ""],
    [f.size, d.size_gb ? fmt(S.stSizeGb, { n: Math.round(d.size_gb) }) : ""],
  ].filter(([, v]) => v);
}

function create(params = {}) {
  const id = String(params.id || "");
  const storeId = params.store || "steam";
  const card = params.card || {};
  const hero = h("img.st-hero", { alt: "", decoding: "async" });
  const shade = h("div.st-shade");
  const title = h("h1.st-title.clamp2", { text: card.title || "" });
  const short = h("div.st-short.clamp3");
  const priceBox = h("div.st-price-big");
  const mainLabel = h("span.btn-label", { text: S.stLoading });
  const main = h("div.btn.st-main", { "data-focus": true, "data-focus-default": true }, mainLabel);
  const second = h("div.btn.is-secondary.st-second", { "data-focus": true, hidden: true }, h("span.btn-label"));
  const web = h("div.btn.is-secondary.is-round.st-web", { "data-focus": true }, icon("globe"));
  // "Description" is at the top next to Buy (request 2026-10-27: "no longer under the images, but at the top next to Buy")
  const more = h("div.btn.is-secondary.st-more", { "data-focus": true, hidden: true }, icon("info"), h("span.btn-label", { text: S.stMore }));
  const buttons = h("div.st-buttons", { "data-focus-group": true }, main, second, more, web);
  const note = h("div.st-note");
  const facts = h("div.st-facts");
  const shots = h("div.st-shots", { "data-focus-group": true });
  const shotsSub = h("div.st-sub", { text: S.stShots });
  const lower = h("div.st-lower", shotsSub, shots);
  const page = h("div.st-page", title, short, priceBox, buttons, note, facts, lower);
  const el = h("div.store-item", hero, shade, page);
  let d = null;
  let serial = 0;
  let loading = false;
  // E132: trailer in the header image (muted) and as tiles; the page only knows the app ID with the answer from store.item
  ensureStyle("hub-info");              // the trailer styling (.trailer) lives there; the store page needs it even without the hub
  let trailers = [];
  let trailerFor = "";
  const steamId = () => (storeId === "steam" && /^\d+$/.test(id) ? id
    : d && /^\d+$/.test(String(d.steam_appid || "")) ? String(d.steam_appid) : "");
  const bg = createTrailer(el, { music: false, attach: (t) => { hero.after(t); }, source: (e) => storeTrailer(e.appid) });

  function price() {
    priceBox.replaceChildren();
    if (!d || d.owned) return;
    if (d.discount) priceBox.append(h("span.st-disc", { text: "−" + fmt(S.dlPercent, { n: d.discount }) }), h("span.st-old", { text: d.original }));
    if (d.price) priceBox.append(h("span.st-price", { text: d.price }));
  }

  // Without having costs: free
  const freeToGet = () => !!d.free;

  const mine = (j) => (j.store || "steam") === storeId && j.id === id;

  function job() {
    const jobs = store.state.store_jobs || [];
    return jobs.find(mine) || (d && d.job ? { ...d.job, id } : null);
  }

  // What the main button does right now
  function action() {
    if (!d) return null;
    const j = job();
    const jobLabel = j && (j.percent ? fmt(S.stJobPercent, { text: j.text, n: j.percent }) : j.text);
    if (j) return { id: "loading", label: jobLabel, off: true };
    if (d.installed) return { id: "play", label: S.stPlay };
    if (d.owned) return { id: "install", label: S.stInstall, off: d.installable === false };
    if (d.coming_soon && !d.buyable) return { id: "soon", label: S.stSoon, off: true };
    if (!d.loggedIn) return { id: "login", label: fmt(S.stLoginStore, { store: STORE_NAMES[storeId] }) };
    return { id: "buy", label: freeToGet() ? S.stGetFree : S.stBuy };
  }

  function paintButtons() {
    const a = action();
    mainLabel.textContent = a ? a.label : S.stLoading;
    main.dataset.action = a ? a.id : "";
    main.classList.toggle("is-off", !!(a && a.off));
    const j = job();
    // E99: an uninstall cannot be cancelled; an installed Steam game with an open
    // update is called "Play" (not "Install") and only gets the hint
    second.hidden = !j || j.state === "removing";
    second.querySelector(".btn-label").textContent = S.stCancelDl;
    note.textContent = !d ? "" : j ? "" : d.installed ? (d.update_pending ? S.stUpdatePending : d.updateHint || "") : d.hint ? d.hint
      : d.owned && d.library ? fmt(S.stFacts.target + ": " + S.stTargetFree, { path: d.library.path, n: d.library.free_gb })
        : !d.owned && !d.loggedIn ? loginHint(storeId)
          : !d.owned ? S.stBuyHint : "";
    nav.ensure();
  }

  function paint() {
    title.textContent = d.title;
    short.textContent = d.short || "";
    hero.src = d.hero;
    hero.onerror = () => { hero.onerror = null; hero.src = (d.screenshots || [])[0] || d.image; };
    price();
    facts.replaceChildren(...factRows(d, storeId).map(([k, v]) => h("div.st-fact", h("span", { text: k }), h("b.ell", { text: v }))));
    paintShots();
    more.hidden = !d.about;
    paintButtons();
    loadTrailers();
  }

  // Images: one tile per trailer in front (E132), then the screenshots. Focus stays on the same tile.
  function paintShots() {
    const focused = shots.querySelector(".is-focus");
    const keep = focused ? (focused.dataset.movie ? "m" + focused.dataset.movie : "i" + focused.dataset.i) : "";
    const tiles = trailers.map((t, n) => h("div.st-shot.st-trailer", { "data-focus": true, dataset: { movie: t.movie, n } },
      // Without a preview image from Steam the page's header image; the play symbol distinguishes the tile
      t.poster || (d && d.hero) ? h("img", { alt: "", src: t.poster || d.hero, decoding: "async", loading: "lazy" }) : null,
      h("div.st-trailer-mark", icon("play"), h("span.ell", { text: t.name || S.stTrailer }))));
    const pics = ((d && d.screenshots) || []).map((src, i) => h("div.st-shot", { "data-focus": true, dataset: { i } },
      h("img", { alt: "", src, decoding: "async", loading: "lazy" })));
    shots.replaceChildren(...tiles, ...pics);
    // Without images the whole lower part is dropped
    const any = tiles.length + pics.length > 0;
    shotsSub.hidden = !any;
    lower.hidden = !any;
    if (keep) {
      const again = [...shots.children].find((c) => (c.dataset.movie ? "m" + c.dataset.movie : "i" + c.dataset.i) === keep);
      if (again) nav.focus(again);
    }
    nav.ensure();
  }

  // Trailers of this game (only with a Steam app ID): tiles and the muted one in the header image. Steam pages ask right away with
  // store.item (early), so that the tiles appear with the images and the focus does not jump; other shops only
  // when store.item names a steam_appid.
  function applyTrailers(appid, r) {
    trailerFor = appid;
    trailers = r && r.ok && Array.isArray(r.trailers) ? r.trailers : [];
    bg.setEntry(trailers.length ? { id: "store:" + appid, kind: "game", appid } : null);
  }

  async function loadTrailers() {
    const appid = steamId();
    if (!appid || appid === trailerFor) return;
    trailerFor = appid;
    const r = await storeTrailers(appid);
    if (trailerFor !== appid) return;
    applyTrailers(appid, r);
    if (trailers.length) paintShots();
  }

  function viewMedia(start) {
    const appid = steamId();
    const items = [...trailers.map((t) => ({ kind: "video", name: t.name,
      load: async () => { const r = await storeTrailer(appid, t.movie, true); const x = r && r.ok && r.trailer;
        return x ? (x.av || x.video) : null; } })),
    ...((d && d.screenshots) || []).map((src) => ({ kind: "image", src }))];
    // The muted trailer in the header image stops meanwhile and comes back afterwards after the rest time
    const entry = trailers.length ? { id: "store:" + appid, kind: "game", appid } : null;
    bg.setEntry(null);
    const layer = mediaViewer({ items, start });
    if (!layer) { bg.setEntry(entry); return; }
    const close = layer.close;
    layer.close = (reason) => { close(reason); if (!layer.reopened) { layer.reopened = true; bg.setEntry(entry); } };
    window.__storeMedia = layer;
  }

  // Without a page (first load failed, web-ui-4) the main button reads "Try again" and
  // reloads; before, it only said "The store is currently unreachable.", locked, with no way out
  // except back. If a later reload fails, the page stays usable with the old state.
  async function load() {
    const mine = ++serial;
    loading = true;
    if (!d) {
      mainLabel.textContent = S.stLoading;
      main.dataset.action = "";
      main.classList.add("is-off");
    }
    const early = storeId === "steam" && /^\d+$/.test(id) && trailerFor !== id ? storeTrailers(id) : null;
    let r;
    try { r = await call("store.item", { store: storeId, id, card: params.card || null }); } catch (e) { r = { ok: false, message: e && e.message }; }
    if (mine !== serial) return;
    loading = false;
    if (!r || r.ok === false || !r.item) {
      const why = (r && r.message) || S.stFailed;
      if (d) { paintButtons(); note.textContent = why; return; }
      mainLabel.textContent = S.retry;
      main.dataset.action = "retry";
      main.classList.remove("is-off");
      note.textContent = why;
      nav.ensure();
      return;
    }
    d = r.item;
    if (early) {
      const t = await early;
      if (mine !== serial) return;
      applyTrailers(id, t);
    }
    paint();
  }

  async function press() {
    if (!d) {
      if (loading) { sound.play("edge"); return; }
      load();
      return;
    }
    const a = action();
    if (!a || a.off) { sound.play("edge"); return; }
    if (a.id === "play") { if (d.entryId) activateEntry({ id: d.entryId, title: d.title, kind: "game", installed: true, available: true }); return; }
    if (a.id === "login") { await storeLogin(storeId); return; }
    if (a.id === "buy") { await openStoreUrl("store.buy", { store: storeId, id, slug: d.slug || "", title: d.title }); return; }
    if (a.id === "install") {
      const r = await installSteamGame(id, d.title);
      if (r && r.cancelled) return;
      if (r && r.ok) toast({ title: d.title, body: r.message || "", icon: "download" });
      else messageDialog({ title: d.title, text: (r && r.message) || S.errorGeneric });
      load();
    }
  }

  async function cancel() {
    const j = job();
    const update = !!(j && j.kind === "update");          // an update: the game stays
    const yes = await confirm({ title: update ? S.stCancelUpdateTitle : S.stCancelTitle,
      text: fmt(update ? S.stCancelUpdateText : S.stCancelText, { title: d.title }), ok: S.stCancelOk, cancel: S.stKeep });
    if (!yes) return;
    const r = await call("store.cancel", { store: storeId, id }).catch((e) => ({ ok: false, message: e && e.message }));
    if (!(r && r.ok)) messageDialog({ title: d.title, text: (r && r.message) || S.errorGeneric });
  }

  // Description: panel for paging (up/down, right stick; shared building block, E99)
  function about() {
    const text = h("div.st-about", { text: d.about });
    scrollTextDialog({ title: d.title, box: h("div.st-about-box", text), body: text });
  }

  // Without a trailer as before the image viewer; with trailers the shared view (E132)
  function viewShot(start) {
    if (trailers.length) { viewMedia(trailers.length + start); return; }
    const list = d.screenshots || [];
    imageViewer({ count: list.length, start, src: (i) => list[i], caption: (i) => fmt(S.stImageOf, { n: i + 1, total: list.length }), fill: true });
  }

  // Below (images, description) the page moves up, at least by --st-lower-shift and so
  // far that the selected element is fully visible above the key hints: with more than one
  // row of screenshots the fixed offset did not reach "Description" (request 2026-10-21).
  // Measured without the shift (offsetTop in the page), not in the middle of the movement.
  el.addEventListener("nav-focus", (e) => {
    const inLower = lower.contains(e.target);
    page.classList.toggle("is-lower", inLower);
    if (!inLower) { page.style.removeProperty("--fx-y"); return; }
    const t = e.target.closest("[data-focus]") || e.target;
    let top = 0;
    for (let n = t; n && n !== page; n = n.offsetParent) top += n.offsetTop;
    const room = innerHeight - cssPx("--st-bottom-room") - cssPx("--st-page-top");
    const shift = Math.max(cssPx("--st-lower-shift"), top + t.offsetHeight - room);
    page.style.setProperty("--fx-y", -Math.round(shift) + "px");
  });
  main.addEventListener("press", press);
  second.addEventListener("press", cancel);
  // Globe: the game's page in the browser (like Buy)
  web.addEventListener("press", () => openStoreUrl("store.buy", { store: storeId, id, slug: (d && d.slug) || "" }));
  more.addEventListener("press", about);
  shots.addEventListener("press", (e) => {
    const t = e.target.closest(".st-shot");
    if (!t) return;
    if (t.dataset.movie) viewMedia(Number(t.dataset.n) || 0); else viewShot(Number(t.dataset.i) || 0);
  });

  load();
  return {
    el,
    onEvent(event, payload) {
      if (event === "state" && payload && "store_jobs" in payload && d) {
        const had = !!(d.job);
        const now = (payload.store_jobs || []).some(mine);
        if (had && !now) load(); else paintButtons();
      // Images of the library (reason "art") change nothing here; the rebuild would otherwise take the focus away from the screenshots
      } else if (event === "lib.changed" && d && !(payload && payload.reason === "art")) load();
      // Back from the browser (Buy, Log in) and bought (E71): also reload without a page (web-ui-4)
      else if (event === "state" && payload && "foreground" in payload && !payload.foreground) load();
      // id "" means: everything of this shop anew (login)
      else if (event === "store.owned" && payload && (payload.store || storeId) === storeId && (payload.id === id || !payload.id)) load();
    },
    onShow(info) { nav.ensure(); if (info && info.back) load(); },
    destroy() { bg.destroy(); },
    get trailer() { return bg.stats; },
  };
}

export default { id: "store-item", create };
