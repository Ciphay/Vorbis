// Steam profile (Settings › Connected accounts › Steam). The core answers accounts.steam.profile with the local part at
// once (Aurelia's profile, library totals, Vorbis history, latest trophies); the public web part (level, hours in the last
// two weeks) follows as the event accounts.steam.profile.web and is merged in without moving the layout.
// Rows: latest achievements (opens the trophies overview), recent games, activity, then Switch account / Sign out.
import { h, hint, ensureStyle, skelDelay } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { S, fmt, whenText } from "../core/strings.js";
import { createRowList } from "../components/rows.js";
import { confirm, messageDialog } from "../components/dialog.js";
import { ensureTrophyStyle } from "../components/trophies.js";
import { openSteamLogin } from "../components/steam-login.js";

const STATUS = { online: "acStatusOnline", offline: "acStatusOffline", away: "acStatusAway", busy: "acStatusBusy" };

function create() {
  ensureTrophyStyle();
  ensureStyle("steam-profile");
  const titleEl = h("h1.flow-title.ell", { text: S.acProfileTitle });
  const subEl = h("div.flow-sub.ell");
  const panel = h("div.tr-panel.sp-panel");
  const list = createRowList({ alwaysFocus: true, emptyText: "", onPress: (row) => { press(row); return true; } });
  list.scrollbar.classList.add("flow-scroll", "tr-scroll");
  const el = h("div.flow.tr-screen.sp-screen", titleEl, subEl, panel, h("div.tr-list", list.el), list.scrollbar,
    h("div.hints", [hint("btn-cross", S.trHintOpen), hint("btn-circle", S.hintBack)]));
  let serial = 0;
  let profile = null;
  let web = null;

  const bars = () => [0, 1, 2].map((i) => h("span.skel-bar", { style: "--skel-delay:" + skelDelay(i * 120) }));

  // The newest achievements: icon, name, game and when (the rest of them is in the trophies overview)
  function ribbonStrip(p) {
    if (!p.ribbon.length) return h("div.sp-muted", { text: S.acRibbonNone });
    return h("div.sp-ribbon", p.ribbon.slice(0, 3).map((r) => h("div.sp-ribbon-item",
      h("div.sp-ribbon-icon", r.icon ? h("img", { alt: "", src: r.icon, decoding: "async" }) : null),
      h("div.sp-ribbon-text", h("div.ell", { text: r.name }), h("div.sp-ribbon-sub.ell", { text: [r.game, whenText(r.time)].filter(Boolean).join(" · ") })))));
  }

  function paintPanel(p) {
    const sub = [S[STATUS[p.status]] || "", p.country, p.since ? fmt(S.acSince, { year: new Date(p.since * 1000).getFullYear() }) : ""];
    subEl.textContent = sub.filter(Boolean).join(" · ");
    const level = web && web.level ? h("span.sp-level.is-reveal", { text: fmt(S.acLevel, { n: web.level }) }) : null;
    panel.replaceChildren(
      h("div.sp-head", p.avatar ? h("img.sp-avatar", { alt: "", src: p.avatar, decoding: "async" }) : h("div.sp-avatar"),
        h("div.sp-name", h("div.ell", { text: p.name }), h("span.sp-dot.is-" + p.status), level)),
      p.bio ? h("div.sp-bio", { text: p.bio }) : null,
      h("div.sp-totals", { text: fmt(S.acTotals, { games: p.totals.games, installed: p.totals.installed, hours: p.totals.hours }) }),
      h("div.sp-sub", { text: S.acRibbon }), ribbonStrip(p));
  }

  function hours(title, base) {
    const w = web && web.hours2w && web.hours2w[title];
    return w ? fmt(S.acHours2w, { n: Number(w).toLocaleString(S.locale, { maximumFractionDigits: 1 }) })
      : base ? fmt(S.acHours, { n: Number(base).toLocaleString(S.locale, { maximumFractionDigits: 1 }) }) : "";
  }

  function rows(p) {
    const out = [];
    const r0 = p.ribbon[0];
    out.push({ id: "ribbon", type: "action", label: S.acRibbonOpen, section: S.acRibbon,
      note: p.ribbon.slice(0, 3).map((r) => r.name).join(" · "),
      art: r0 && r0.icon ? { id: "ac:ribbon", title: r0.name, kind: "app", system: true, art: { tile: r0.icon } } : undefined });
    if (p.recent.length) {
      p.recent.forEach((g) => out.push({ id: "recent:" + g.id, type: "info", label: g.title, value: hours(g.title, g.hours),
        note: [g.last ? whenText(g.last) : "", g.week ? fmt(S.acThisWeek, { n: Number(g.week).toLocaleString(S.locale, { maximumFractionDigits: 1 }) }) : ""]
          .filter(Boolean).join(" · "),
        art: { id: g.id, title: g.title, kind: "game", art: g.art || {} }, section: S.acRecent }));
    }
    if (p.activity.length) {
      p.activity.forEach((a, i) => out.push({ id: "act:" + i, type: "info",
        label: fmt(S[a.kind === "unlocked" ? "acUnlocked" : a.kind === "installed" ? "acInstalledAct" : "acPlayed"], { title: a.title }),
        value: a.time ? whenText(a.time) : "", section: S.acActivity }));
    }
    if (!p.recent.length && !p.activity.length) out.push({ id: "none", type: "info", label: S.acNothing, section: S.acActivity });
    out.push({ id: "switch", type: "action", label: S.acSwitch, section: S.acActions });
    out.push({ id: "signout", type: "action", label: S.acSignOut });
    return out;
  }

  function paint() {
    if (!profile) return;
    if (!profile.signedIn) {
      subEl.textContent = "";
      panel.replaceChildren(h("div.sp-muted", { text: S.acSignedOut }));
      list.setRows([{ id: "signin", type: "action", label: S.acSignIn }]);
    } else {
      paintPanel(profile);
      list.setRows(rows(profile));
    }
    nav.ensure();
  }

  async function load() {
    const mine = ++serial;
    panel.replaceChildren(...bars());
    list.setLoading();
    let r = null;
    try { r = await call("accounts.steam.profile"); } catch (e) { r = null; }
    if (mine !== serial) return;
    if (!r) { panel.replaceChildren(h("div.sp-muted", { text: S.acProfileFail })); list.setRows([]); return; }
    profile = r;
    web = null;
    paint();
  }

  async function press(row) {
    if (!row) return;
    if (row.id === "ribbon") router.go("trophies");
    else if (row.id === "switch" || row.id === "signin") { if (await openSteamLogin()) load(); }
    else if (row.id === "signout") {
      const can = await call("accounts.steam.canSwitch").catch(() => null);
      if (!can || !can.ok) { await messageDialog({ title: S.acSignOut, text: (can && can.message) || S.acLoginBlocked }); return; }
      if (await confirm({ title: S.acSignOutAsk, text: S.acSignOutText, ok: S.acSignOut, cancel: S.cancel }) !== true) return;
      const r = await call("accounts.steam.logout").catch((e) => ({ ok: false, message: e && e.message }));
      if (r && r.ok) load();
      else await messageDialog({ title: S.acSignOut, text: (r && r.message) || S.acProfileFail });
    }
  }

  load();
  return {
    el,
    onPad(button) {
      if (button === "l2" || button === "r2") { list.page(button === "r2" ? 1 : -1); return true; }
      return false;
    },
    onEvent(event, payload) {
      if (event === "accounts.steam.profile.changed") load();
      else if (event === "accounts.steam.profile.avatar" && profile && payload && payload.steamId === profile.steamId) { profile.avatar = payload.avatar; paint(); }
      else if (event === "accounts.steam.profile.web" && profile && payload && payload.steamId === profile.steamId) { web = payload; paint(); }
      else if (event === "accounts.steam.profile.ribbon" && profile && payload && payload.steamId === profile.steamId) {
        profile.ribbon = payload.ribbon || []; profile.activity = payload.activity || profile.activity; paint();   // the fresh trophies, fetched behind
      }
    },
    onShow() { nav.ensure(); list.update(); },
    destroy() { serial += 1; },
  };
}

export const screens = [{ id: "steam-profile", create }];
