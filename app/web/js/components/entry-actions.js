// What can be done with a library entry: start (with all confirmation prompts), close,
// options menu, information, hide, pick launch file, images, delete. Home, hub and
// library all use the same code. Also the error dialog of a launch and the power menu of the Home.
// E127: "Adjust logo" (options menu, game settings) with live preview in the hub; E128: launch effect on the focus ring.
// E140: "Uninstall" for tiles backed by a Flatpak (apps.uninstall).
// E141: "Hide" for apps with a way back (Settings > Apps > Hidden apps); Close asks with the core's
// sentence if it would abort something (app.closeNote, e.g. a download in the App Store).
import { call, on, role } from "../core/bridge.js";
import { h, hint, cssMs, cssPx, settledRect, reducedMotion } from "../core/dom.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { S, fmt } from "../core/strings.js";
import { store } from "../core/store.js";
import { router } from "../core/router.js";
import { confirm, dialog, infoDialog, logDialog, CLOSED } from "./dialog.js";
import { openLayer } from "./layer.js";
import { openMenu } from "./menu.js";
import { toast } from "./toast.js";
import { installJobFor } from "./install-progress.js";
import { askText } from "./osk-input.js";
import { openPowerMenu as powerMenu, switchToDesktopMode, finishInHome } from "../overlay/power-menu.js";

export function isRunning(entry) {
  return !!entry && (entry.running || store.isRunning(entry.id));
}

// The game is being ended right now (asked politely, grace period running). Bringing it to the front would be
// wrong: it would be killed hard seconds later. A press restarts it instead, as soon as
// it is gone (the core handles that in app.launch).
export function isClosing(entry) {
  return !!entry && store.isClosing(entry.id);
}

// Archive game whose launch file still has to be chosen (the core reports it as unavailable)
export function needsExe(entry) {
  return !!entry && (entry.tags || []).includes("needs-exe");
}

// E105 (part P5): missing app or ROM entry without an emulator, with a catalog id. The core passes it
// to the page as a marker "setup:<id>" in tags (library/apps.py, library/roms.py; detail stays in the core),
// the page also accepts setup_id on the entry. The main button is then called "Install".
export function setupTarget(entry) {
  if (!entry || entry.installed !== false) return "";
  const tag = (entry.tags || []).find((t) => typeof t === "string" && t.startsWith("setup:"));
  const id = entry.setup_id || (entry.detail && entry.detail.setup_id) || (tag ? tag.slice(6) : "");
  return typeof id === "string" && /^[a-z0-9][a-z0-9-]*$/.test(id) ? id : "";
}

// Step "Apps" (app tile) or "Consoles" (ROM entry: id of an emulator) with only this
// entry preselected; from the overlay via ui.open (screens/setup.js)
function openSetup(entry) {
  const screen = entry.kind === "app" ? "setup-apps" : "setup-emus";
  const params = { from: "tile", only: setupTarget(entry) };
  if (role === "home" && router.known(screen)) router.go(screen, params);
  else call("ui.open", { screen, params }).catch((e) => fail(e));
}

// Purchased Steam game that is not installed yet (Aurelia): "Install" calls store.install, like the store
export function aureliaInstallId(entry) {
  if (!entry || entry.installed !== false || !(entry.tags || []).includes("aurelia-install")) return "";
  const m = /^steam:(\d+)$/.exec(entry.id || "");
  return m ? m[1] : "";
}

export function canStart(entry) {
  if (installJobFor(entry)) return true;                                   // installing: "Cancel" is operable
  if (setupTarget(entry) || aureliaInstallId(entry)) return true;          // E105: "Install" is operable
  return !!entry && entry.installed !== false && (entry.available !== false || needsExe(entry));
}

// Label of the main button
export function mainLabel(entry) {
  if (!entry) return "";
  if (installJobFor(entry)) return S.cancel;                               // installing: the button becomes Cancel
  if (entry.installed === false) return setupTarget(entry) || aureliaInstallId(entry) ? S.setupTileInstall : S.notInstalled;
  if (needsExe(entry) && !isRunning(entry)) return S.chooseExe;
  if (entry.available === false) return S.unavailable;
  if (isClosing(entry)) return store.isSyncing(entry.id) ? S.syncing : S.closing;
  if (isRunning(entry)) return S.resume;
  return entry.kind === "app" ? S.open : S.play;
}

const fail = (e, title) => toast({ title: title || S.error, body: (e && e.message) || S.errorGeneric, icon: "warn", sound: "error" });

// Main button: start, bring to front, or first pick the launch file
// Install a Steam game through Aurelia (store.install). With more than one disk the core answers needsLibrary and the
// player picks the disk (the Aurelia library on it); the call is repeated with library=<path>. Returns the final answer.
export async function installSteamGame(id, title) {
  const ask = (extra = {}) => call("store.install", { store: "steam", id, title, ...extra })
    .catch((e) => ({ ok: false, message: e && e.message }));
  // The menu opens at once (placeholder rows); the disks arrive from the core. Whether there is room is only said after the
  // choice: the core answers with its "not enough space" sentence then.
  let first = null;
  const late = ask().then((r) => {
    first = r;
    if (!(r && r.needsLibrary && Array.isArray(r.libraries) && r.libraries.length)) return null;     // error: nothing to ask
    return r.libraries.map((l) => ({ id: l.path, label: fmt(S.installDisk, { disk: l.label || l.path, free: l.free_gb }),
      note: l.path, icon: "storage" }));
  });
  const choice = await openMenu([], { cls: "menu-mid", late, title: fmt(S.installWhere, { title: title || "" }) });
  if (!choice) return first && !first.needsLibrary ? first : { ok: false, cancelled: true };
  return ask({ library: choice });
}

export function activateEntry(entry) {
  if (needsExe(entry) && !isRunning(entry)) return chooseExe(entry);
  return launchEntry(entry);
}

// Starts an entry or brings it to the front. Returns true if the launch is running.
export async function launchEntry(entry) {
  if (setupTarget(entry)) { openSetup(entry); return false; }     // E105: install instead of start
  const installing = installJobFor(entry);
  if (installing) {
    const r = await call("store.cancel", { store: "steam", id: String(installing.id) }).catch((e) => ({ ok: false, message: e && e.message }));
    toast({ title: entry.title, body: (r && r.message) || S.cancel, icon: r && r.ok ? "check" : "warn", sound: r && r.ok ? false : "error" });
    return false;
  }
  const installId = aureliaInstallId(entry);
  if (installId) {
    const r = await installSteamGame(installId, entry.title);
    if (r && r.cancelled) return false;
    toast({ title: entry.title, body: (r && r.message) || (r && r.ok ? S.setupTileInstall : S.errorGeneric), icon: r && r.ok ? "check" : "warn", sound: r && r.ok ? false : "error" });
    return false;
  }
  if (!canStart(entry)) return false;
  try {
    if (isRunning(entry) && !isClosing(entry)) {
      launchRing();
      await call("app.focus", { id: entry.id });
      return true;
    }
    try {
      launchRing();
      let result = await call("app.launch", { id: entry.id });
      if (result && result.needsConfirm === "close-other") {
        const other = result.other || {};
        const yes = await confirm({
          title: fmt(S.startOtherTitle, { title: entry.title }),
          text: fmt(S.startOtherText, { other: other.title || S.unknown }),
          ok: S.start,
        });
        if (!yes) return false;
        result = await call("app.launch", { id: entry.id, closeOther: true });
      }
      return !!(result && result.ok);
    } catch (e) {
      throw e;
    }
  } catch (e) {
    // The core always also reports a launch error (LaunchError) as the app.error event; for that
    // showAppError shows exactly one dialog. Everything else (bridge, component failed) we report here.
    if (!(e && e.error === "LaunchError")) await showAppError({ id: entry.id, title: entry.title, message: e && e.message, log: "", phase: "start" });
    return false;
  }
}

// A Steam game that has an update: the question comes while it starts (the loading screen is already up, the check never delays the click).
// "Update" ends the launch and queues the download, "Not now" lets it open as it is. The check never holds the game back: any problem
// (offline, Steam slow) is "no update".
export async function askUpdateDuringLaunch(entry) {
  const appId = String(entry.id).startsWith("steam:") ? String(entry.id).split(":")[1] : "";
  if (!appId) return;
  const found = await call("store.updateCheck", { store: "steam", id: appId }).catch(() => null);
  if (!(found && found.update)) return;
  const title = found.title || entry.title;
  const yes = await confirm({ title: fmt(S.gameUpdateTitle, { title }), text: S.gameUpdateText, ok: S.gameUpdateOk, cancel: S.gameUpdateLater });
  if (!yes) {
    call("store.updateSkip", { store: "steam", id: appId }).catch(() => {});
    return;
  }
  call("app.kill", { id: entry.id }).catch(() => {});          // the launch that has already started ends
  try {
    const r = await call("store.update", { store: "steam", id: appId, title });
    toast({ title, body: (r && r.message) || S.errorGeneric, icon: r && r.ok ? "download" : "warn", sound: r && r.ok ? false : "error" });
  } catch (e) {
    toast({ title, body: (e && e.message) || S.errorGeneric, icon: "warn", sound: "error" });
  }
}

// E128: launch effect on the focus ring (requested). When launching from the Home, the ring of the element used for
// launching (focus tile of the row or the hub's main button below) expands outward and fades (base.css
// .is-launch-ring: --fx-s/--fx-o, once, no continuous animation). Not with "reduce motion". The class goes away
// on the element's next focus or after the timeout; then the ring fades in as usual (ring-in).
const LAUNCH_RING_KEEP_MS = 1500;      // how long the ring stays off after the effect, in case the focus stays
function launchRing() {
  if (role !== "home" || reducedMotion()) return;
  const el = nav.current;
  if (!el || !el.closest('.screen[data-screen="home"]') || !el.matches(".tile, .hub-main")) return;
  let timer = null;
  const off = () => { clearTimeout(timer); el.classList.remove("is-launch-ring"); el.removeEventListener("nav-focus", off); };
  el.addEventListener("nav-focus", off);
  el.classList.remove("is-ring-return");      // tile-row.js: its keyframes would take precedence
  el.classList.add("is-launch-ring");
  timer = setTimeout(off, cssMs("--t-ring-launch") + LAUNCH_RING_KEEP_MS);
}

// Two sentences say the same if they are equal without punctuation and quotation marks
// (also for the loading screen, screens/loading.js: one version instead of two, E99)
export function sameSentence(a, b) {
  const norm = (t) => String(t || "").toLowerCase().replace(/[\s.…!?:„“"»«]+/g, " ").trim();
  return !!a && !!b && norm(a) === norm(b);
}

// Error of a launch or unexpected end (app.error event): one dialog. The heading
// distinguishes "did not come about" from "was running and crashed"; the log is offered
// only if there is one; if the launch file is missing, a button leads to the selection.
export async function showAppError(p) {
  const title = p.title || S.unknown;
  const crashed = p.phase === "run" || p.code === "crashed";
  const head = fmt(crashed ? S.crashTitle : S.launchErrorTitle, { title });
  const exe = p.code === "needs-exe" && p.id;
  // E101: Proton damaged, with no intact fallback version (being re-downloaded or missing entirely):
  // a path to Settings > Updates > Proton versions (progress, install)
  const proton = p.code === "proton-damaged" && role === "home";
  // If the core's sentence only says what the heading already says ("... ended unexpectedly"),
  // it is not repeated below; with a log, the line points to it
  let text = p.message || S.errorGeneric;
  if (sameSentence(text, head)) text = p.log ? S.crashLogHint : "";
  for (;;) {
    const buttons = [{ id: "ok", label: S.ok }];
    if (exe) buttons.push({ id: "exe", label: S.chooseExe });
    if (proton) buttons.push({ id: "proton", label: S.protonOpen });
    if (p.log) buttons.push({ id: "log", label: S.showLog });
    const result = await dialog({ title: head, text, buttons, initial: exe ? "exe" : "ok" });
    if (result === "exe") { await chooseExe({ id: p.id, title }); return; }
    if (result === "proton") { await openSettingsPage("system.proton", S.protonOpen, S.protonCrumb, "updates"); return; }
    if (result !== "log") return;
    if (await logDialog({ title: fmt(S.logTitle, { title }), text: p.log }) === CLOSED) return;
  }
}

// Open a settings page directly (E101: "Proton versions" from the error dialog of a launch).
// As from within Settings: the areas on the left as signposts, the page's area highlighted;
// without areas (core not answering) a single column. Circle goes back to where you came from.
// area: the highlighted area if it is not in the page's name (system.proton lives under Updates, E133).
export async function openSettingsPage(page, title, crumb, area = String(page).split(".")[0]) {
  let categories = [];
  try { categories = ((await call("settings.categories")) || {}).categories || []; } catch (e) { categories = []; }
  const context = categories.some((c) => c && c.id === area) ? { categories, selected: area } : null;
  return router.go("settings-page", { id: page, title: title || "", crumb: crumb || S.settings, context });
}

// Launch file selection. ref: id of the entry ("local:...") or of a job ("job-...");
// candidates: already known candidates (job), otherwise the page asks lib.exeCandidates.
export async function chooseExe(entry, { ref, candidates } = {}) {
  let list = candidates;
  if (!list) {
    try { list = (await call("lib.exeCandidates", { id: entry.id })).candidates || []; } catch (e) { fail(e, entry.title); return false; }
  }
  if (!list.length) { toast({ title: entry.title, body: S.exeNone, icon: "warn" }); return false; }
  const current = list.find((c) => c.current);
  const choice = await openMenu(
    list.map((c) => ({ id: c.path, label: c.path, note: c.current ? S.exeCurrent : (Array.isArray(c.why) ? c.why.join(", ") : "") })),
    { cls: "menu-center", title: fmt(S.exeTitle, { title: entry.title }), initial: current ? current.path : null });
  if (!choice) return false;
  try {
    const result = await call("install.setExe", { jobId: ref || entry.id, exe: choice });
    if (!result || result.ok === false) { fail(result, entry.title); return false; }
    toast({ title: entry.title, body: S.exeSaved, icon: "check", sound: false });
    return true;
  } catch (e) { fail(e, entry.title); return false; }
}

// Confirmation "... close?". E141: if closing would abort something (app.closeNote, e.g. a download in the App Store),
// it says so and reads "... close anyway?"; focus is on "Cancel" as always.
// For Home and Control Center (overlay/panels.js). Returns false (cancelled), "busy" (the sentence was confirmed) or
// "plain" (the usual confirmation).
export async function askClose({ id, title, kind }) {
  let note = "";
  try { note = ((await call("app.closeNote", { id })) || {}).note || ""; } catch (e) { note = ""; }
  if (note) return (await confirm({ title: fmt(S.closeBusyTitle, { title }), text: note, ok: S.closeBusyOk })) ? "busy" : false;
  const yes = await confirm({
    title: kind === "app" ? fmt(S.closeAppTitle, { title }) : S.closeGameTitle,
    text: fmt(S.closeGameText, { title }),
    ok: S.close,
  });
  return yes ? "plain" : false;
}

// Closing after askClose. confirmed only if the core's sentence is already confirmed; if something started since the
// confirmation (needsConfirm, E141), the page asks once more
export async function closeConfirmed(id, asked = "plain") {
  const r = await call("app.close", asked === "busy" ? { id, confirmed: true } : { id });
  if (r && r.needsConfirm) {
    if (!await confirm({ title: r.title || "", text: r.text || "", ok: r.ok || S.closeBusyOk })) return false;
    await call("app.close", { id, confirmed: true });
  }
  return true;
}

// Confirmation "... close?" and closing
export async function closeEntry(entry) {
  const asked = await askClose({ id: entry.id, title: entry.title, kind: entry.kind });
  if (!asked) return false;
  try {
    return await closeConfirmed(entry.id, asked);
  } catch (e) { fail(e); return false; }
}

async function setHidden(entry, hidden) {
  try {
    await call("lib.hide", { id: entry.id, hidden });
    // E141: apps disappear from the Home; the notice names the way back
    const app = entry.kind === "app";
    toast({ title: app ? entry.title : S.library, body: fmt(hidden ? (app ? S.hiddenAppToast : S.hiddenToast) : S.unhiddenToast, { title: entry.title }),
      icon: hidden ? "eye-off" : "eye", sound: false, ...(app && hidden ? { stay: 5000 } : {}) });
  } catch (e) { fail(e); }
}

// Favorite (E99, lib.setFavorite): own console value, it overrides Steam's "Favorites" collection
async function setFavorite(entry, favorite) {
  try {
    await call("lib.setFavorite", { id: entry.id, favorite });
    toast({ title: S.library, body: fmt(favorite ? S.favAddedToast : S.favRemovedToast, { title: entry.title }), icon: "star", sound: false });
  } catch (e) { fail(e, entry.title); }
}

// Rename (E90): on-screen keyboard with the current name. An empty name or "Reset
// name" (title "") restores the source name.
async function renameEntry(entry, title) {
  if (title === undefined) {
    let text = null;
    try {
      text = await askText({ title: fmt(S.renameTitle, { title: entry.title }), initial: entry.title || "" });
    } catch (e) { fail(e); return false; }
    if (text === null) return false;
    title = text.trim();
    if (title === entry.title) return false;
  }
  try {
    const result = await call("lib.rename", { id: entry.id, title });
    const now = (result && result.entry && result.entry.title) || title;
    toast({ title: S.library, body: fmt(title ? S.renamedToast : S.renameResetToast, { title: now }), icon: "check", sound: false });
    return true;
  } catch (e) { fail(e, entry.title); return false; }
}

// Delete own archive game: first to the trash. If the folder is already gone, the
// core offers to remove just the entry (can_forget): second confirmation, then forget.
export async function deleteEntry(entry) {
  const yes = await confirm({ title: fmt(S.delTitle, { title: entry.title }), text: S.delText, ok: S.delOk });
  if (!yes) return false;
  try {
    let result = await call("install.delete", { id: entry.id });
    // Manually added game (E91): the core names the folder, only after this confirmation does it move
    if (result && result.ok === false && result.code === "confirm-folder" && result.folder) {
      const sure = await confirm({ title: S.delFolderTitle, text: fmt(S.delFolderText, { title: entry.title }), detail: result.folder, ok: S.delFolderOk });
      if (!sure) return false;
      result = await call("install.delete", { id: entry.id, folder: result.folder });
    }
    if (result && result.ok === false && result.can_forget) {
      const forget = await confirm({ title: S.forgetTitle, text: fmt(S.forgetText, { message: result.message || "" }), ok: S.forgetOk });
      if (!forget) return false;
      result = await call("install.delete", { id: entry.id, forget: true });
    }
    if (!result || result.ok === false) { fail(result, entry.title); return false; }
    toast({ title: entry.title, body: result.message || "", icon: "trash", sound: false });
    return true;
  } catch (e) { fail(e, entry.title); return false; }
}

// Folder deleted by hand (E91): just remove the entry from the list, nothing happens on disk
async function forgetEntry(entry) {
  try {
    const result = await call("lib.forget", { id: entry.id });
    toast({ title: S.library, body: (result && result.message) || S.errorGeneric, icon: result && result.ok ? "trash" : "warn", sound: result && result.ok ? false : "error" });
    return !!(result && result.ok);
  } catch (e) { fail(e, entry.title); return false; }
}

// "Remove from library" (Aurelia shortcut, manual game): only the shortcut goes; folder and prefix stay
async function removeShortcut(entry) {
  try {
    const result = await call("lib.removeShortcut", { id: entry.id });
    toast({ title: S.library, body: (result && result.message) || S.errorGeneric, icon: result && result.ok ? "trash" : "warn", sound: result && result.ok ? false : "error" });
    return !!(result && result.ok);
  } catch (e) { fail(e, entry.title); return false; }
}

// "Reload images" for an entry (network; can take seconds)
export async function refetchArt(entry) {
  toast({ title: entry.title, body: S.artFetchBusy, icon: "download", sound: false, stay: 1800 });
  try {
    const result = await call("lib.fetchArt", { id: entry.id });
    toast({ title: entry.title, body: (result && result.message) || S.errorGeneric, icon: result && result.ok ? "check" : "info", sound: false });
    return !!(result && result.ok);
  } catch (e) { fail(e, entry.title); return false; }
}

// ---------------------------------------------------------------- E127: adjust logo per game
// Runs above the hub currently showing the entry (Home or game page; from the library the game page opens first).
// D-pad moves, L1/R1 and L2/R2 change the size in small and large steps respectively, triangle resets,
// cross saves (lib.setOption logo), circle cancels. The hub draws the preview itself (event
// couch-logo-preview, components/hub.js). Limits and default as in library/model.py LOGO_LIMITS, LOGO_DEFAULT:
// x, y in heights of the logo box, s factor.
const LOGO_LIMITS = { x: [-0.5, 4.0], y: [-1.2, 0.1], s: [0.5, 1.6] };
const LOGO_MOVE = 0.04;              // per D-pad press (about 6 pixels at 1080p)
const LOGO_SIZE = 0.05;              // L1/R1
const LOGO_SIZE_BIG = 0.2;           // L2/R2
const LOGO_WAIT_MS = 2500;           // how long the logo may take to decode on the freshly opened game page
const LOGO_MOVES = { left: ["x", -LOGO_MOVE], right: ["x", LOGO_MOVE], up: ["y", -LOGO_MOVE], down: ["y", LOGO_MOVE] };
const LOGO_SIZES = { l1: -LOGO_SIZE, r1: LOGO_SIZE, l2: -LOGO_SIZE_BIG, r2: LOGO_SIZE_BIG };

// Only games with their own logo image (even if the background already carries the title: the logo stays visible)
export function hasLogo(entry) {
  const art = (entry && entry.art) || {};
  return !!(entry && !entry.system && entry.kind === "game" && art.logo);
}

const round3 = (x) => Math.round(x * 1000) / 1000;

// Stored form as in model.logo_value: numbers within the limits, {} = default
export function logoValue(v) {
  const src = v && typeof v === "object" ? v : {};
  const out = {};
  for (const [key, [lo, hi]] of Object.entries(LOGO_LIMITS)) {
    const d = key === "s" ? 1 : 0;
    const x = typeof src[key] === "number" && Number.isFinite(src[key]) ? src[key] : d;
    out[key] = round3(Math.min(hi, Math.max(lo, x)));
  }
  return out.x === 0 && out.y === 0 && out.s === 1 ? {} : out;
}

// The entry's logo image on the topmost screen (null: no hub showing this entry)
function shownLogo(id) {
  const top = router.top;
  const screen = top && top.inst && top.inst.el;
  if (!screen) return null;
  return [...screen.querySelectorAll(".hub-logo")].find((el) => el.dataset.id === id && el.querySelector("img")) || null;
}

function waitLogo(id, ms) {
  return new Promise((resolve) => {
    const until = performance.now() + ms;
    const look = () => {
      const el = shownLogo(id);
      if (el || performance.now() > until) resolve(el);
      else setTimeout(look, 100);
    };
    look();
  });
}

const logoPreview = (id, value, saved = false) =>
  document.dispatchEvent(new CustomEvent("couch-logo-preview", { detail: { id, value, saved } }));

export async function adjustLogo(entry) {
  if (role !== "home" || !hasLogo(entry)) return false;
  if (!shownLogo(entry.id) && router.known("hub")) router.go("hub", { entry });
  if (!await waitLogo(entry.id, LOGO_WAIT_MS)) {
    toast({ title: entry.title, body: S.logoMissing, icon: "info", sound: false });
    return false;
  }
  const saved = logoValue(entry.options && entry.options.logo);
  const now = { x: 0, y: 0, s: 1, ...saved };
  const size = h("span.logo-adjust-size");
  const save = h("div.btn.logo-adjust-save", { "data-focus": true }, h("span.btn-label", { text: S.logoSave }));
  const panel = h("div.logo-adjust",
    h("div.logo-adjust-head", h("span.logo-adjust-title", { text: S.logoAdjust }), size),
    h("div.hints.logo-adjust-hints", hint(S.logoKeysMove, S.logoHintMove), hint(S.logoKeysSize, S.logoHintSize),
      hint("btn-triangle", S.logoHintReset), hint("btn-circle", S.cancel)),
    save);
  let done = false;
  const paint = () => {
    size.textContent = fmt(S.logoSizeValue, { n: Math.round(now.s * 100) });
    logoPreview(entry.id, logoValue(now));
  };
  const change = (key, delta, repeat) => {
    const [lo, hi] = LOGO_LIMITS[key];
    const next = round3(Math.min(hi, Math.max(lo, now[key] + delta)));
    if (next === now[key]) { sound.play("edge", { repeat }); return; }
    now[key] = next;
    sound.play("focus", { repeat });
    paint();
  };
  const finish = (keep) => {
    if (done) return;
    done = true;
    layer.close(keep ? "saved" : "cancel");
  };
  async function persist() {
    const value = logoValue(now);
    finish(true);
    try {
      await call("lib.setOption", { id: entry.id, key: "logo", value });
      logoPreview(entry.id, value, true);
      sound.play("select");
      toast({ title: entry.title, body: Object.keys(value).length ? S.logoSaved : S.logoResetDone, icon: "check", sound: false });
    } catch (e) {
      logoPreview(entry.id, null);
      fail(e, entry.title);
    }
  }
  const layer = openLayer({
    panel, cls: "is-clear is-logo-adjust", name: "logo-adjust", initial: save,
    onPad(button, ev) {
      const repeat = !!(ev && ev.repeat);
      if (LOGO_MOVES[button]) { change(LOGO_MOVES[button][0], LOGO_MOVES[button][1], repeat); return true; }
      if (button in LOGO_SIZES) { change("s", LOGO_SIZES[button], repeat); return true; }
      if (repeat) return true;
      if (button === "triangle") { Object.assign(now, { x: 0, y: 0, s: 1 }); sound.play("select"); paint(); return true; }
      if (button === "cross") { persist(); return true; }
      if (button === "circle") { sound.play("back"); finish(false); return true; }
      return true;                       // everything else does nothing here (not even Options and PS briefly)
    },
    onBack: () => finish(false),
    // Without saving (Cancel, screen underneath changes): the preview goes back to the saved value
    onClose: (reason) => { done = true; if (reason !== "saved") logoPreview(entry.id, null); },
  });
  paint();
  return true;
}

// Ids from lib.get.actions that belong in the menu (the main button handles Start and Resume)
const MENU_ACTIONS = new Set(["close", "settings", "exe", "art", "art-fetch", "rename", "rename-reset", "info", "saves", "forget", "remove-shortcut",
  "favorite", "unfavorite", "hide", "unhide", "delete", "uninstall", "update"]);

// Entries of the options menu: what lib.get.actions names, in that order, nothing beyond
// that. If the core does not answer, the smallest own default remains.
function menuItems(entry, detail) {
  const fromCore = detail && Array.isArray(detail.actions) ? detail.actions.filter((a) => MENU_ACTIONS.has(a.id)) : null;
  if (fromCore && fromCore.length) {
    const items = [];
    for (const a of fromCore) {
      if ((a.id === "delete" || a.id === "uninstall") && items.length) items.push({ sep: true });
      items.push({ id: a.id, label: a.label });
    }
    return items;
  }
  const items = [];
  if (isRunning(entry)) items.push({ id: "close", label: entry.kind === "game" ? S.menuCloseGame : S.menuClose });
  items.push({ id: "info", label: S.menuInfo });
  return items;
}

// Position of the panel at an element (focus tile, cover, "..."): to its right, at the right edge to the
// left, top edges aligned, always fully on screen (07 6.7: panel at x=356, y=126 next to the 168 tile)
function placeAt(panel, anchor) {
  const a = settledRect(anchor);
  const gap = cssPx("--menu-anchor-gap");
  const margin = cssPx("--picker-view-margin");
  let left = a.right + gap;
  if (left + panel.offsetWidth > innerWidth - margin) left = a.left - gap - panel.offsetWidth;
  const top = Math.max(margin, Math.min(innerHeight - margin - panel.offsetHeight, a.top));
  panel.style.left = Math.max(margin, left) + "px";
  panel.style.top = top + "px";
}

// Options menu of an entry (07 section 6.7). The panel sits at the chosen tile (anchor)
// and says at the top which game it is about.
// Uninstall Steam game through Aurelia (E69): the game files are removed, saves are kept.
async function uninstallStore(entry) {
  const yes = await confirm({ title: fmt(S.uninstallTitle, { title: entry.title }), text: S.uninstallText, ok: S.uninstallOk });
  if (!yes) return false;
  try {
    const r = await call("store.uninstall", { store: "steam", id: String(entry.id).split(":")[1] || "", title: entry.title });
    toast({ title: entry.title, body: (r && r.message) || S.errorGeneric, icon: r && r.ok ? "trash" : "warn", sound: r && r.ok ? false : "error" });
    return !!(r && r.ok);
  } catch (e) { fail(e, entry.title); return false; }
}

// Uninstall Flatpak app (E140): confirmation, then the core (flatpak uninstall of exactly this id, its data under
// ~/.var/app stays). If the app is running, only the sentence "close first"
async function uninstallFlatpak(entry, appId) {
  if (isRunning(entry)) {
    toast({ title: entry.title, body: fmt(S.uninstallAppRunning, { title: entry.title }), icon: "warn", sound: "error" });
    return false;
  }
  const yes = await confirm({ title: fmt(S.uninstallTitle, { title: entry.title }), text: fmt(S.uninstallAppText, { title: entry.title, id: appId }), ok: S.uninstallOk });
  if (!yes) return false;
  toast({ title: entry.title, body: fmt(S.uninstallAppBusy, { title: entry.title }), icon: "trash", sound: false, stay: 4000 });
  try {
    const r = await call("apps.uninstall", { id: entry.id });
    toast({ title: entry.title, body: (r && r.message) || S.errorGeneric, icon: r && r.ok ? "trash" : "warn", sound: r && r.ok ? false : "error" });
    return !!(r && r.ok);
  } catch (e) { fail(e, entry.title); return false; }
}

// extra: additional items from the caller (Home: "Move tile"), before "Hide" or before "Uninstall";
// their choice goes to onExtra(id). System tiles (Files, Media gallery, E140) show only these items
export async function openEntryMenu(entry, { anchor = null, extra = [], onExtra = null } = {}) {
  if (!entry) return;
  if (entry.system) {
    if (!extra.length) return;
    const pick = await openMenu(extra, {
      cls: "menu-entry", title: entry.title,
      onOpen: (layer) => { if (anchor && anchor.isConnected) placeAt(layer.el.querySelector(".menu"), anchor); },
    });
    if (pick && onExtra && extra.some((i) => i.id === pick)) onExtra(pick);
    return;
  }
  let detail = null;
  try { detail = await call("lib.get", { id: entry.id }); } catch (e) { detail = null; }
  const current = (detail && detail.entry) || entry;
  const items = menuItems(current, detail);
  if (extra.length) {
    // before "Hide"; without that, before the divider to "Uninstall" (E140: apps)
    let at = items.findIndex((i) => i.id === "hide" || i.id === "unhide");
    if (at < 0) at = items.findIndex((i) => i.sep);
    items.splice(at < 0 ? items.length : at, 0, ...extra);
  }
  // E127: "Adjust logo" after "Change image" (otherwise before "Information"), only for games with a logo
  if (role === "home" && hasLogo(current)) {
    const art = items.findIndex((i) => i.id === "art");
    const info = items.findIndex((i) => i.id === "info");
    items.splice(art >= 0 ? art + 1 : info >= 0 ? info : items.length, 0, { id: "logo", label: S.menuLogo });
  }
  const choice = await openMenu(items, {
    cls: "menu-entry", title: current.title,
    onOpen: (layer) => { if (anchor && anchor.isConnected) placeAt(layer.el.querySelector(".menu"), anchor); },
  });
  switch (choice) {
    case "close": await closeEntry(current); break;
    case "settings": router.go("game-settings", { id: current.id, title: current.title }); break;
    case "exe": await chooseExe(current); break;
    case "art": router.go("art-picker", { entry: current, fetch: (detail.actions || []).some((a) => a.id === "art-fetch") }); break;
    case "art-fetch": await refetchArt(current); break;
    case "logo": await adjustLogo(current); break;
    case "rename": await renameEntry(current); break;
    case "rename-reset": await renameEntry(current, ""); break;
    case "info": {
      // Reload: the core only looks for the saves folder after the first lib.get (E63)
      let fresh = detail;
      try { fresh = (await call("lib.get", { id: current.id })) || detail; } catch (e) { fresh = detail; }
      await infoDialog({ title: current.title, items: (fresh && fresh.info) || [] });
      break;
    }
    case "saves": router.go("saves", { id: current.id, title: current.title }); break;
    case "favorite": await setFavorite(current, true); break;
    case "unfavorite": await setFavorite(current, false); break;
    case "hide": await setHidden(current, true); break;
    case "unhide": await setHidden(current, false); break;
    case "forget": await forgetEntry(current); break;
    case "remove-shortcut": await removeShortcut(current); break;
    case "delete": await deleteEntry(current); break;
    case "update": {
      try {
        const r = await call("store.update", { store: "steam", id: String(current.id).split(":")[1] || "", title: current.title });
        toast({ title: current.title, body: (r && r.message) || S.errorGeneric, icon: r && r.ok ? "download" : "warn", sound: r && r.ok ? false : "error" });
      } catch (e) { fail(e, current.title); }
      break;
    }
    case "uninstall": {
      const action = ((detail && detail.actions) || []).find((a) => a.id === "uninstall") || {};
      if (action.flatpak) await uninstallFlatpak(current, String(action.flatpak));
      else await uninstallStore(current);
      break;
    }
    default:
      if (choice && onExtra && extra.some((i) => i.id === choice)) onExtra(choice);
  }
}

// Power menu of the Home (icon in the header): the same component as in the Control Center
// (overlay/power-menu.js), with the explanation for the focused entry, a fresh core sentence before the
// confirmation and the notice "The console is being turned off ..." until the end. "Open Steam Big
// Picture" always asks briefly here and names the way back.
export function openPowerMenu(anchor) {
  const rect = anchor && anchor.isConnected ? settledRect(anchor) : { right: innerWidth - cssPx("--m-status-right") };
  return powerMenu({ anchor: rect, placement: "top", fail: (e) => fail(e, S.homePower) });
}

// Secondary button "Switch to desktop mode" (hub of the "Desktop" app)
export function desktopMode() {
  return switchToDesktopMode({ fail: (e) => fail(e, S.homePower) });
}

// Starts an entry by its id (launch file from Downloads or the file explorer,
// E93): first fetch the fresh state, then the usual path with all confirmations
export async function startById(id) {
  let detail = null;
  try { detail = await call("lib.get", { id }); } catch (e) { fail(e); return false; }
  if (!detail || !detail.entry) return false;
  return activateEntry(detail.entry);
}

// Screens the overlay has the Home open (RPC ui.open, docs/RPC.md): power off etc.
// from the Control Center while an app is running (overlay/power-menu.js handToHome), the check
// of an archive, the settings. Unknown names are ignored by the page.
let uiOpenedAt = 0;
// A screen was just opened from the overlay: the Home coming to the front must not pull the page back to the board
export function uiOpenedRecently() { return performance.now() - uiOpenedAt < 2500; }

if (role === "home") {
  on("ui.open", (p) => {
    uiOpenedAt = performance.now();
    // The shell shows the Home only after this: the screen is already in place when it appears
    let sent = false;
    const ready = () => { if (!sent) { sent = true; call("ui.ready", {}).catch(() => null); } };
    requestAnimationFrame(() => requestAnimationFrame(ready));
    setTimeout(ready, 150);
    if (p && p.screen === "power-ending") finishInHome(p.params || {}, { fail: (e) => fail(e, S.homePower) });
    // Archive from the browser (Control Center > Downloads, E59): straight to the installer check
    else if (p && p.screen === "install-check" && p.params && p.params.path) {
      router.go("install-check", { path: String(p.params.path), name: String(p.params.name || "") });
    }
    // “Launch” of a program from Control Center > Downloads (E93)
    else if (p && p.screen === "launch" && p.params && p.params.id) startById(String(p.params.id));
    // Gear in the Control Center: the settings, unless they are already on top
    else if (p && p.screen === "settings" && !(router.top && router.top.id === "settings")) router.go("settings");
    // A screen the overlay page does not have (handover): the Home opens it
    else if (p && p.handover && router.known(p.screen)) router.go(p.screen, p.params || {});
  });
}
