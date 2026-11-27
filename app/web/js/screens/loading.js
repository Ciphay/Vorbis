// Loading screen when an app starts (07 section 6.6): the game's background, tile image in the
// middle, title, phase text from the core, progress (percent for the prefix copy, otherwise a
// running bar). It stays until the app is in front, an error occurs or the start ends.
// Circle cancels the start after a confirmation (app.kill also cancels the confirmation and the copy);
// when handing over to Steam there is nothing left to cancel.
//
// setupLaunchFlow() connects the app.launching and app.error events to this screen
// and the error dialog (called from main.js).
import { h, hint } from "../core/dom.js";
import { call, on } from "../core/bridge.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { artBox } from "../components/art.js";
import { confirm } from "../components/dialog.js";
import { askUpdateDuringLaunch, showAppError, sameSentence } from "../components/entry-actions.js";

const END_PHASES = ["done", "visible", "failed", "cancelled"];

export function create(params) {
  const entry = params.entry || { id: params.id, title: params.title || "", art: {} };
  const hero = entry.art && entry.art.hero;
  const titleText = fmt(S.launching, { title: entry.title });
  const text = h("div.load-text.ell", { text: sameSentence(params.text, titleText) ? "" : params.text || "" });
  const bar = h("div.load-bar.progress.is-plain.is-busy", h("i"));
  const note = h("div.load-note", { hidden: true });
  const cancelHint = h("div.hints.load-hint", hint("btn-circle", S.launchHintCancel));
  const cover = h("div.load-cover", artBox(entry, { withTitle: false }));
  const partial = !(entry.art && Object.keys(entry.art).length);       // opened from the core's event alone: the cover shows once the entry is known
  if (partial) cover.style.visibility = "hidden";
  const heroBox = h("div.load-hero-box", hero ? h("img.load-hero", { src: hero, alt: "", decoding: "async" }) : null);
  heroBox.style.display = "contents";
  const titleEl = h("div.load-title.clamp2", { text: titleText });
  const el = h("div.loading" + (params.text === false ? ".is-art-only" : "") + (params.under ? ".is-under" : ""), { dataset: { id: entry.id } },
    heroBox,
    cover,
    titleEl,
    text, bar, note, cancelHint);
  // Opens at once with what the core's event knows (title); it fades in like any screen, so there is no hard cut to a dark picture
  let phase = "";
  let asking = false;

  function setPhase(p) {
    phase = (p && p.phase) || phase;
    let words = (p && p.text) || (phase === "confirm" ? S.loadConfirm : "");
    // In the "starting" phase the core reports the same sentence as the heading: not twice.
    // A second line only exists for phases with their own text (prepare, confirm, closing-other ...).
    if (sameSentence(words, titleText)) words = "";
    if (words || phase !== "prepare") text.textContent = words;
    const percent = p && typeof p.percent === "number" ? Math.max(0, Math.min(100, p.percent)) : null;
    bar.classList.toggle("is-busy", percent === null);
    bar.style.setProperty("--p", percent === null ? 0 : percent / 100);
    // Steam games: Aurelia launches the game, the first time this takes a while (E57).
    const steamGame = entry.source === "steam";
    note.hidden = !steamGame;
    if (steamGame) note.textContent = S.loadSteamGame;
  }

  async function cancel() {
    if (asking) return;
    asking = true;
    const yes = await confirm({ title: S.cancelLaunchTitle, text: fmt(S.cancelLaunchText, { title: entry.title }), ok: S.cancelLaunchOk });
    asking = false;
    if (!yes) return;
    try { await call("app.kill", { id: entry.id }); } catch (e) { /* already not running: the core reports via app.changed */ }
    // The loading screen closes in any case: nobody should get stuck here
    if (params.onCancel) params.onCancel();
  }

  if (params.phase) setPhase(params.phase);
  return {
    el,
    id: entry.id,
    setPhase,
    setEntry(full) {
      if (!full) return;
      if (full.title) titleEl.textContent = fmt(S.launching, { title: full.title });
      cover.replaceChildren(artBox(full, { withTitle: false }));
      cover.style.animation = "none";
      void cover.offsetWidth;
      cover.style.animation = "";
      cover.style.visibility = "";
      const img = full.art && full.art.hero;
      heroBox.replaceChildren(...(img ? [h("img.load-hero", { src: img, alt: "", decoding: "async", style: "animation: load-hero-in var(--t-screen) var(--ease-std) both" })] : []));
      note.hidden = full.source !== "steam";
      if (full.source === "steam") note.textContent = S.loadSteamGame;
    },
    // Title, progress and the cancel hint belong to starting; under a running game (or while it has no window) only the picture stays
    setMode(mode) {
      el.classList.toggle("is-art-only", !mode || mode.text === false);
      el.classList.toggle("is-under", !!(mode && mode.under));       // under a running game: only the background art, no cover square
    },
    onPad(button, ev) {
      if (el.classList.contains("is-art-only")) return false;
      if (button === "circle" && !ev.repeat) cancel();
      return true;
    },
  };
}

// The launch screen is the Home window's content under every game: the core says what the Home window shows (state.base): the
// Home, or the launch screen of an entry - with its text while the game prepares and starts, art only while the game runs or
// has no window for a moment (the screen under the game, like the logo under a Steam game). The Control Center opens over it
// like over any screen; going Home or the end of the game brings the Home back (the core changes state.base).
export function setupLaunchFlow() {
  let shown = null;                 // {id, inst}
  const phases = new Map();         // entry -> last app.launching event (the screen may open after the event came)
  const asked = new Set();          // entries for which the "update while it starts" question was already offered in this launch

  async function entryFor(id) {
    try { return (await call("lib.get", { id })).entry; } catch (e) { return { id, title: id, art: {} }; }
  }
  function hide() {
    if (!shown) return;
    shown = null;
    router.close("loading");
  }
  async function show(id, text, under) {
    const mine = { id, inst: null, serial: ++serial };
    shown = mine;
    const known = (store.state.running || []).find((r) => r.entryId === id);
    const entry = { id, title: (phases.get(id) && phases.get(id).title) || (known && known.title) || id, source: String(id).startsWith("steam:") ? "steam" : "", art: {} };
    mine.inst = router.go("loading", { entry, phase: phases.get(id) || null, text, under, onCancel: () => { if (shown === mine) hide(); } });
    if (text && !asked.has(id)) { asked.add(id); askUpdateDuringLaunch(entry); }
    const full = await entryFor(id);
    if (shown === mine && mine.inst && mine.inst.setEntry) mine.inst.setEntry(full);
  }
  let serial = 0;
  function sync() {
    const base = store.state.base;
    if (!base || base.kind !== "splash" || !base.entry) { hide(); return; }
    if (shown && shown.id === base.entry) {
      if (shown.inst) shown.inst.setMode({ text: !!base.text, under: !!base.under });
      return;
    }
    hide();
    sound.play("launch");
    show(base.entry, !!base.text, !!base.under);
  }

  on("app.launching", (p) => {
    if (!p || !p.id) return;
    if (END_PHASES.includes(p.phase)) { phases.delete(p.id); asked.delete(p.id); return; }
    phases.set(p.id, p);
    if (shown && shown.id === p.id && shown.inst && shown.inst.setPhase) shown.inst.setPhase(p);
  });
  on("app.error", (p) => {
    sound.play("error");
    showAppError(p || {});
  });
  store.subscribe(["base"], () => sync());
  sync();
  document.addEventListener("couch-launch-end", (e) => {
    if (shown && e.detail && shown.id === e.detail.id) hide();
  });
  return { get active() { return !!(shown && shown.inst); } };
}

export default { id: "loading", create };
