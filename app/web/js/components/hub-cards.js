// Useful cards below the hub (E125), for Home and game page: instead of "Source", "Proton version" … from lib.get
//   Trophies          progress, tiers, line at the bottom edge (E124; Steam games only) – Cross: list of the game
//   Your screenshots  the last photo of the game as an image (gallery.list) – Cross: gallery filtered to the game
//   News              the newest announcement with date (game.news) – Cross: its text, from there "Open in browser"
//   About the game    genre, release year, Metacritic (game.info) – Cross: the long description
// If something is missing the others move up; with none at all (non-Steam game without photos, apps, system tiles) the
// technical cards from lib.get remain (hub.js). The technical data is always under "…" › Information.
// Das Foto kommt als Vorschaubild (gallery.thumbs, 640x360), nie als 4K-Datei.
// Each source returns [] or a card {order (< 50 = useful), kind, label, value, sub?, image?, progress?, extra?,
// clamp?, press?} for hub.addCardSource (hub.js draws it; with press the card is selectable).
import { call } from "../core/bridge.js";
import { router } from "../core/router.js";
import { S, fmt, whenText } from "../core/strings.js";
import { gameInfo, gameNews, wantsInfo } from "./gameinfo.js";
import { hasTrophies, trophyGame, openTrophies, percentText, tierCounts } from "./trophies.js";
import { showNews, showAbout } from "./hub-sections.js";

const SHOTS = 6;                  // this many photos are requested by the card (only the newest is shown, the count from 6 means "more than")

async function trophyCard(entry) {
  if (!hasTrophies(entry)) return [];
  const r = await trophyGame(entry.id);
  const p = r && r.ok && r.progress;
  if (!p || !p.total) return [];
  return [{ order: 10, kind: "trophies", label: S.trTitle, value: fmt(S.trOf, { n: p.unlocked, total: p.total }),
    sub: percentText(p.percent), progress: (p.percent || 0) / 100, extra: tierCounts(p.tiers, { cls: "hub-card-tiers" }),
    press: () => openTrophies({ id: entry.id, title: entry.title, entry }) }];
}

async function shotsCard(entry) {
  if (!entry || entry.system || entry.kind !== "game") return [];
  let r = null;
  try { r = await call("gallery.list", { game: entry.title, id: entry.id, limit: SHOTS }); } catch (e) { return []; }
  const items = (r && r.items) || [];
  const last = items[0];
  if (!last) return [];
  let thumb = last.thumb;
  if (!thumb) {
    try {
      const t = await call("gallery.thumbs", { paths: [last.path] });
      thumb = t && t.thumbs ? t.thumbs[last.path] : null;
    } catch (e) { thumb = null; }
  }
  const n = items.length;
  const count = r.truncated ? fmt(S.hcShotsMany, { n }) : n === 1 ? S.hcShotsOne : fmt(S.hcShotsCount, { n });
  return [{ order: 20, kind: "shots", label: S.hcShots, value: count, sub: whenText(last.time), image: thumb || "",
    press: () => router.go("gallery", { game: entry.title }) }];
}

async function newsCard(entry) {
  if (!wantsInfo(entry)) return [];
  const r = await gameNews(entry.id);
  const news = r && r.ok && r.steam && Array.isArray(r.steam.news) ? r.steam.news : [];
  const n = news[0];
  if (!n || !n.title) return [];
  return [{ order: 30, kind: "news", label: [S.hiNews, whenText(n.date)].filter(Boolean).join(" · "), value: n.title, clamp: true,
    press: () => showNews(entry, n) }];
}

function yearOf(release) {
  const m = /\b(19|20)\d{2}\b/.exec(String(release || ""));
  return m ? m[0] : "";
}

async function aboutCard(entry) {
  if (!wantsInfo(entry)) return [];
  const r = await gameInfo(entry.id);
  const d = r && r.ok && r.steam;
  if (!d) return [];
  const genres = (d.genres || []).slice(0, 2).join(", ");
  const year = d.coming_soon ? "" : yearOf(d.release);
  const meta = d.metacritic ? fmt(S.hcMeta, { n: d.metacritic }) : "";
  const value = genres || year || meta;
  if (!value) return [];
  const sub = [genres ? year : "", meta && value !== meta ? meta : ""].filter(Boolean).join(" · ");
  const long = d.about && d.about.length > (d.short || "").length + 40;
  return [{ order: 40, kind: "about", label: S.hiAbout, value, sub, press: long ? () => showAbout(d) : null }];
}

// hub.js asks them for every entry after the rest time; the styling (css/trophies.css) is loaded by the "Trophies" section,
// which every hub has
export const CARD_SOURCES = [trophyCard, shotsCard, newsCard, aboutCard];
