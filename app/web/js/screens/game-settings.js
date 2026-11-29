// Game settings of an entry (07 section 11.2): one column with the general
// row building blocks, title = name of the game. Values from lib.get, changes via lib.setOption
// (the launch file of an archive game via install.setExe, which checks it against the game folder).
//
// Which row appears depends on the launch way (startWay; E20: every row has a backend or is dropped, E99):
//   steam     couch-aurelia-game (E57): Aurelia starts the game. The helper gives FSR 4 and HDR to the
//             invisible Steam (launch.steam_game_env); resolution, frame rate, performance overlay and
//             pausing are handled by the console as for any game. Proton version and controller (Steam Input)
//             are set by Steam. No launch options: whether Steam accepts them invisibly via steam://run
//             or asks first is unconfirmed.
//   windows   own Proton start (launch/proton.py)
//   linux     native.py (Linux programs taken over from Lutris and local ones): without Proton, FSR 4, HDR and without
//             “As Xbox controller”/"Direkt"
//   other     emulators: only the general rows
//
// Own jump spots (E99): In pointer mode "hold Create + D-pad/L1/R1" remembers the pointer position
// in the game (option pad_spots); here they can be reset. lib.get.pointer = the game runs
// in pointer mode (also via “Automatic”, e.g. Hearthstone).
//
// Global switches (E41, lib.get.globals): If FSR 4, HDR or SDL is off for all games under Settings > Games,
// a game cannot override that. The row is then locked on
// “Off” and says why, instead of offering an ineffective “On”.
//
// Key mapping (E109): With “As keyboard and mouse” the row “Button mapping” opens the sub-screen
// game-keys (registered here): one target per pad button (option pad_keys via lib.setOption), presets,
// reset. Only what differs from E64 is stored ({} = default), like library/model.pad_keys_value.
// Takes effect from the next start (launch.spec.apply_pad_keys). Steam games: not here (Steam Input, E64).
//
// Logo (E127): Games with a logo have the row “Adjust logo”. It closes the game settings and adjusts the
// logo in the hub underneath (entry-actions.adjustLogo, option logo); from the library the game page opens for this.
import { call, on } from "../core/bridge.js";
import { after } from "../core/dom.js";
import { router } from "../core/router.js";
import { S, fmt } from "../core/strings.js";
import { adjustLogo, hasLogo, logoValue } from "../components/entry-actions.js";
import { createPageScreen } from "./settings.js";

const SPOTS_RESET = "pad_spots_reset";     // row “Reset jump points” (no option, an action)
const KEYS_ROW = "pad_keys_page";          // row "Tastenbelegung": opens game-keys (no option)
const KEYS_PRESET = "pad_keys_preset";     // game-keys: choice of the preset
const KEYS_RESET = "pad_keys_reset";       // game-keys: reset (confirmation)
const LOGO_ROW = "logo_adjust";            // E127: "Logo anpassen" (no option, an action)
// Mirror of library/model.py (PAD_KEY_BUTTONS, PAD_KEY_TARGETS, PAD_KEYS_DEFAULT, PAD_KEY_PRESETS) as JSON
// between the markers: tests/unit/input/test_padmouse_keys.py compares both sides
const PAD_KEYS = /* E109-pad-keys */ {
  "buttons": ["cross", "circle", "square", "triangle", "l1", "r1", "l2", "r2", "l3", "r3", "options", "create",
    "dpad_up", "dpad_down", "dpad_left", "dpad_right"],
  "targets": ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l", "m", "n", "o", "p", "q", "r", "s", "t", "u", "v",
    "w", "x", "y", "z", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9",
    "f10", "f11", "f12", "space", "enter", "esc", "tab", "backspace", "shift", "ctrl", "alt", "up", "down", "left", "right",
    "mouse_left", "mouse_right", "mouse_middle", "wheel_up", "wheel_down", "none"],
  "default": {"cross": "space", "circle": "c", "square": "r", "triangle": "e", "l1": "q", "r1": "f", "l2": "mouse_right",
    "r2": "mouse_left", "l3": "shift", "r3": "mouse_middle", "options": "esc", "create": "tab", "dpad_up": "up",
    "dpad_down": "down", "dpad_left": "left", "dpad_right": "right"},
  "presets": {
    "standard": {},
    "shooter": {"cross": "space", "circle": "ctrl", "square": "r", "triangle": "e", "l1": "q", "r1": "f", "l3": "shift",
      "r3": "v", "dpad_up": "1", "dpad_right": "2", "dpad_down": "3", "dpad_left": "4", "options": "esc", "create": "tab",
      "r2": "mouse_left", "l2": "mouse_right"},
    "racing": {"r2": "w", "l2": "s", "cross": "space", "circle": "c", "square": "r", "triangle": "enter", "l1": "q", "r1": "e",
      "options": "esc", "create": "tab"},
    "adventure": {"cross": "space", "circle": "esc", "square": "e", "triangle": "i", "l1": "q", "r1": "tab", "dpad_up": "m",
      "dpad_down": "j", "dpad_left": "left", "dpad_right": "right", "options": "esc", "create": "tab", "r2": "mouse_left",
      "l2": "mouse_right"}
  }
} /* Ende E109-pad-keys */;

// Stored form like model.pad_keys_value: only known pairs that differ from E64, in the order of the buttons
function padKeys(value) {
  const src = value && typeof value === "object" && !Array.isArray(value) ? value : {};
  const out = {};
  for (const button of PAD_KEYS.buttons) {
    const target = src[button];
    if (typeof target === "string" && PAD_KEYS.targets.includes(target) && target !== PAD_KEYS.default[button]) out[button] = target;
  }
  return out;
}

// Name of the preset that exactly matches the mapping, otherwise "" (custom)
function presetOf(keys) {
  const now = JSON.stringify(padKeys(keys));
  return Object.keys(PAD_KEYS.presets).find((id) => JSON.stringify(padKeys(PAD_KEYS.presets[id])) === now) || "";
}

function keysSummary(keys) {
  const preset = presetOf(keys);
  return preset ? S.gkPresets[preset] : fmt(S.gsKeysOwn, { n: Object.keys(padKeys(keys)).length });
}

// Targets of a button for the choice: letters by their QWERTZ labelling (Y before Z), then like the list;
// the default of this button carries the note “Default”
function targetOptions(button) {
  const letters = PAD_KEYS.targets.slice(0, 26).sort((a, b) => S.gkTargets[a].localeCompare(S.gkTargets[b], "de"));
  return [...letters, ...PAD_KEYS.targets.slice(26)].map((t) => (t === PAD_KEYS.default[button]
    ? { value: t, label: S.gkTargets[t], note: S.gkDefaultNote } : { value: t, label: S.gkTargets[t] }));
}

function keyRows(keys) {
  const own = padKeys(keys);
  const preset = presetOf(own);
  const presets = Object.keys(PAD_KEYS.presets).map((id) => ({ value: id, label: S.gkPresets[id], note: S.gkPresetNotes[id] }));
  if (!preset) presets.push({ value: "", label: S.gkPresetOwn });
  const rows = [
    { id: KEYS_PRESET, type: "select", label: S.gkPreset, value: preset, options: presets, hint: S.gkPresetHint, section: S.gkSectionPreset },
    { id: KEYS_RESET, type: "confirm-action", label: S.gkReset, enabled: Object.keys(own).length > 0, hint: S.gkResetHint,
      section: S.gkSectionPreset, confirm: { title: S.gkResetTitle, text: S.gkResetText, ok: S.gkReset } },
  ];
  for (const button of PAD_KEYS.buttons) {
    rows.push({ id: "pad_key:" + button, button, type: "select", label: S.gkButtons[button],
      value: own[button] || PAD_KEYS.default[button], options: targetOptions(button),
      hint: fmt(S.gkButtonHint, { key: S.gkTargets[PAD_KEYS.default[button]] }), section: S.gkSectionButtons });
  }
  for (const id of ["left", "right", "ps"]) {
    rows.push({ id: "pad_fixed:" + id, type: "info", label: S.gkFixed[id], value: S.gkFixedValues[id], hint: S.gkFixedHint,
      section: S.gkSectionFixed });
  }
  return rows;
}

// Sub-screen game-keys {id, title}: title “Button mapping”, above it the name of the game
function createKeys(params) {
  const id = params.id;
  let keys = {};
  let told = false;                 // “Applies from the next start” once per visit as a notice
  let unsub = null;
  async function save(next) {
    keys = next;                    // immediately: a second row already computes with this state
    await call("lib.setOption", { id, key: "pad_keys", value: next });
    if (told) return { refresh: true };
    told = true;
    return { refresh: true, message: S.gkNextStart };
  }
  return createPageScreen({
    id: "game-keys", title: S.gkTitle, crumb: params.title || "",
    async fetch() {
      const detail = await call("lib.get", { id });
      keys = padKeys(((detail.entry || {}).options || {}).pad_keys);
      return { title: S.gkTitle, rows: keyRows(keys) };
    },
    async set(row, value) {
      if (row.id === KEYS_PRESET) {
        if (!Object.prototype.hasOwnProperty.call(PAD_KEYS.presets, value)) return undefined;   // „Eigene Belegung“
        return save(padKeys(PAD_KEYS.presets[value]));
      }
      if (!row.button) return undefined;
      return save(padKeys({ ...keys, [row.button]: value }));
    },
    async action(row) {
      if (!row || row.id !== KEYS_RESET) return null;
      keys = {};
      await call("lib.setOption", { id, key: "pad_keys", value: {} });
      return { refresh: true, message: S.gkResetDone };
    },
    watch(reload) { unsub = on("lib.changed", (p) => { if (!(p && p.reason === "art")) reload(); }); },
    unwatch() { if (unsub) unsub(); },
  });
}

router.register({ id: "game-keys", create: createKeys });
// Launch way from source and tile badge (lib.get does not deliver detail to the page). Local entries:
// PROTON, Linux programs without badge (local.py). choices.proton is offered by the
// core only to Windows games; the badge carries when the settings part fails (web-ui-3).
function startWay(entry, choices) {
  const badge = entry.badge || "";
  switch (entry.source) {
    case "steam": return "steam";
    case "proton": return "windows";
    case "native": return "linux";
    case "local":
      return badge === "PROTON" || Array.isArray(choices.proton) ? "windows" : "linux";
    default: return Array.isArray(choices.proton) ? "windows" : "other";
  }
}

// The launch file is only chosen where the console starts it itself (launch-proc-7)
function exeWorks(entry, way) {
  return entry.source === "local" && (way === "windows" || way === "linux");
}

function switchRow(id, label, value, globalOn, hint) {
  if (globalOn === false) {
    return { id, type: "select", label, value: "off", options: [{ value: "off", label: S.off }], enabled: false,
      note: S.gsGlobalOff, hint: S.gsGlobalOff, section: S.gsSectionPicture };
  }
  return { id, type: "select", label, value: value || "auto", hint, section: S.gsSectionPicture,
    options: [{ value: "auto", label: S.optAuto }, { value: "off", label: S.off }] };
}

// Size of a DLC: 228 B, 11.8 MB, 11.8 GB (binary units like the rest of the storage figures)
function sizeText(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes, i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return n.toLocaleString(undefined, { maximumFractionDigits: i < 2 ? 0 : 1 }) + " " + units[i];
}
// Branches, DLC and libraries of a Steam game come from the network; the last ones seen are kept, so the page can be shown at once (and
// offline) and the fresh ones replace them when they arrive. localStorage may be missing or full: then there is simply no cache.
const MANAGE_KEY = "vorbis.gs.manage.";
function readManage(id) {
  try {
    const raw = localStorage.getItem(MANAGE_KEY + id);
    const data = raw ? JSON.parse(raw) : null;
    return data && typeof data === "object" ? data : null;
  } catch (e) { return null; }
}
function saveManage(id, manage) {
  try { localStorage.setItem(MANAGE_KEY + id, JSON.stringify(manage)); } catch (e) { /* no cache */ }
}

function buildRows(entry, detail, extra) {
  const o = entry.options || {};
  const g = detail.globals || {};
  const choices = detail.choices || {};
  const rows = [];
  const way = startWay(entry, choices);
  const steam = way === "steam";
  // 2026-10-28: own Windows games also with wine-run (choices.runners only if the script exists). If it is
  // set, the row stays even without the script (the start then fails with a sentence), so that it can be switched back
  const runners = way === "windows" && Array.isArray(choices.runners) ? choices.runners : [];
  const wineRun = way === "windows" && o.runner === "wine-run";
  const win = !wineRun && way === "windows";     // Proton start of the console
  if (runners.includes("wine-run") || wineRun) {
    rows.push({ id: "runner", type: "select", label: S.gsRunner, value: wineRun ? "wine-run" : "proton",
      hint: wineRun ? S.gsRunnerWineHint : S.gsRunnerHint, section: S.gsSectionStart,
      options: [{ value: "proton", label: S.gsRunnerProton }, { value: "wine-run", label: S.gsRunnerWine }] });
  }
  if (win || (steam && choices.aurelia)) {
    const builds = [{ value: "", label: S.gsProtonDefault }, ...(choices.proton || []).map((b) => ({ value: b.value, label: b.label }))];
    if (o.proton && !builds.some((b) => b.value === o.proton)) builds.push({ value: o.proton, label: o.proton });
    rows.push({ id: "proton", type: "select", label: S.gsProton, value: o.proton || "", options: builds, section: S.gsSectionStart });
  }
  if (exeWorks(entry, way) && extra.exe.length) {
    const exes = extra.exe.map((c) => ({ value: c.path, label: c.path }));
    const current = (extra.exe.find((c) => c.current) || {}).path || o.exe || exes[0].value;
    if (!exes.some((x) => x.value === current)) exes.push({ value: current, label: current });
    rows.push({ id: "exe", type: "select", label: S.gsExe, value: current, options: exes, hint: S.gsExeHint, section: S.gsSectionStart });
  }
  if (win || steam) {
    rows.push(switchRow("fsr4", S.gsFsr, o.fsr4, g.fsr4, steam ? S.gsSteamFsrHint : S.gsFsrHint));
    rows.push(switchRow("hdr", S.gsHdr, o.hdr, g.hdr, steam ? S.gsSteamHdrHint : S.gsHdrHint));
    // OptiScaler per game (2026-10-24): Proton downloads and injects it itself, default from
    rows.push({ id: "optiscaler", type: "select", label: S.gsOpti, value: o.optiscaler === "on" ? "on" : "off",
      hint: steam ? S.gsSteamOptiHint : S.gsOptiHint, section: S.gsSectionPicture,
      options: [{ value: "off", label: S.off }, { value: "on", label: S.on }] });
    // DXVK per game (2026-10-28): off = WineD3D (PROTON_USE_WINED3D), default on
    rows.push({ id: "dxvk", type: "select", label: S.gsDxvk, value: o.dxvk === "off" ? "off" : "on",
      hint: steam ? S.gsSteamDxvkHint : S.gsDxvkHint, section: S.gsSectionPicture,
      options: [{ value: "on", label: S.gsDxvkOn }, { value: "off", label: S.gsDxvkOff }] });
  }
  rows.push({ id: "resolution", type: "select", label: S.gsResolution, value: o.resolution || "native", hint: S.gsResolutionHint, section: S.gsSectionPicture,
    options: [{ value: "native", label: S.optNative }, { value: "1440p", label: "1440p" }, { value: "1080p", label: "1080p" }] });
// Only divisors of the refresh rate take effect (E23): the list comes from perf.get (fpsLimits).
  // A different value saved earlier stays visible and can be deselected.
  const limits = (extra.fpsLimits.length ? extra.fpsLimits : [0, 30, 60]).map(Number);
  const current = Number(o.fps_limit) || 0;
  if (!limits.includes(current)) limits.push(current);
  rows.push({ id: "fps_limit", type: "select", label: S.gsFpsLimit, value: current, hint: S.gsFpsHint, section: S.gsSectionPicture,
    options: limits.sort((a, b) => a - b).map((n) => ({ value: n, label: n ? fmt(S.optFps, { n }) : S.optNoLimit })) });
  rows.push({ id: "perf_overlay", type: "select", label: S.gsPerf, value: o.perf_overlay || "", hint: S.gsPerfHint, section: S.gsSectionPicture,
    options: [{ value: "", label: S.optSystem }, { value: "off", label: S.perfOff }, { value: "fps", label: S.perfFps }, { value: "bar", label: S.perfCompact }, { value: "detailed", label: S.perfFull }] });
  // Controller (E74): automatic, as Xbox controller, direct; without controller support (E64) as
  // keyboard and mouse, for pure mouse games as pointer (E97). Xbox and direct only for Windows games (Proton)
  if (win || wineRun || way === "linux") {
    const padOptions = [{ value: "auto", label: S.gsPadAuto },
      ...(win ? [{ value: "xbox", label: S.gsPadXbox }, { value: "direct", label: S.gsPadDirect }] : []),
      { value: "kbm", label: S.gsPadKbm }, { value: "mouse", label: S.gsPadMouse }];
    // A value that this launch way does not know (the page used to offer "Xbox"/"Direkt" to Linux
    // entries too) acts like “Automatic” (pad_mode) and is therefore shown that way (E99)
    const pad = padOptions.some((x) => x.value === o.pad) ? o.pad : "auto";
    // With own key mapping (E109) the list of buttons in gsPadKbmHint is no longer correct
    const ownKeys = Object.keys(padKeys(o.pad_keys)).length > 0;
    const padHint = pad === "kbm" ? (ownKeys ? S.gsPadKbmHintOwn : S.gsPadKbmHint) : pad === "mouse" ? S.gsPadMouseHint : win ? S.gsPadHint : S.gsPadHintNative;
    rows.push({ id: "pad", type: "select", label: S.gsPad, value: pad, hint: padHint,
      section: S.gsSectionPad, options: padOptions });
    if (o.pad === "kbm") {
      rows.push({ id: "pad_look", type: "select", label: S.gsPadLook, value: Number(o.pad_look) || 1, hint: S.gsPadLookHint, section: S.gsSectionPad,
        options: [[0.5, S.gsPadLookSlow], [0.75, S.gsPadLookCalm], [1, S.gsPadLookNormal], [1.5, S.gsPadLookQuick], [2, S.gsPadLookFast]]
          .map(([value, label]) => ({ value, label })) });
      // E109: Tastenbelegung je Spiel, Unterbildschirm game-keys
      rows.push({ id: KEYS_ROW, type: "action", label: S.gsKeys, value: keysSummary(o.pad_keys), hint: S.gsKeysHint, section: S.gsSectionPad });
    }
    // Only a real object counts (a library.json corrupted by hand is treated by the core as empty)
    const own = o.pad_spots && typeof o.pad_spots === "object" && !Array.isArray(o.pad_spots) ? o.pad_spots : {};
    const spots = Object.keys(own).length;
    // keepSpots: The row was already there and stays until the page is left (E99): after
    // resetting it would otherwise vanish for games without pointer mode, and the focus jumped away
    if (pad === "mouse" || detail.pointer || spots || extra.keepSpots) {
      rows.push({ id: SPOTS_RESET, type: "confirm-action", label: S.gsPadSpotsReset, section: S.gsSectionPad,
        enabled: spots > 0, note: spots ? fmt(S.gsPadSpotsCount, { n: spots }) : S.gsPadSpotsNone, hint: S.gsPadSpotsHint,
        confirm: { title: S.gsPadSpotsReset, text: S.gsPadSpotsResetText, ok: S.gsPadSpotsResetOk } });
    }
  }
  // proton.py and native.py append option args
  if (way === "windows" || way === "linux") {
    rows.push({ id: "args", type: "text", label: S.gsArgs, value: o.args || "", hint: S.gsArgsHint, section: S.gsSectionAdvanced });
  }
  // Aurelia games: branch, DLC, verify files, move (store.manage)
  const m = extra.manage;
  if (steam && choices.aurelia && m) {
    const sec = S.gsSectionManage;
    if (m.branches.length > 1) {
      const cur = m.branch || m.branches[0];
      rows.push({ id: "mg_branch", type: "select", label: S.gsBranch, value: cur, hint: S.gsBranchHint, section: sec,
        options: m.branches.map((b) => ({ value: b, label: b })) });
    }
    const here = m.libraries.find((l) => l.current);
    if (m.libraries.length > 1) {
      rows.push({ id: "mg_move", type: "select", label: S.gsMove, value: here ? here.path : m.libraries[0].path, hint: S.gsMoveHint, section: sec,
        options: m.libraries.map((l) => ({ value: l.path, label: fmt(S.gsMoveOpt, { path: l.path, gb: l.free_gb }) })) });
    }
    rows.push({ id: "mg_verify", type: "action", label: S.gsVerify, value: "", hint: S.gsVerifyHint, section: sec });
    for (const d of m.dlc) {
      rows.push({ id: "mg_dlc:" + d.id, type: "select", label: d.size > 0 ? d.name + " · " + sizeText(d.size) : d.name, value: d.enabled ? "on" : "off", hint: S.gsDlcHint, section: S.gsSectionDlc,
        options: [{ value: "on", label: S.on }, { value: "off", label: S.off }] });
    }
  }
  // What Steam itself determines, as a statement with explanation (focusable so that it can be reached)
  if (steam && !choices.aurelia) {
    rows.push({ id: "_steam", type: "info", label: S.gsSteamManaged, value: S.gsSteamManagedValue,
      hint: S.gsSteamManagedHint, section: S.gsSectionAdvanced });
  }
  // E127: logo in the hub (only with a logo image)
  if (hasLogo(entry)) {
    const own = Object.keys(logoValue(o.logo)).length > 0;
    rows.push({ id: LOGO_ROW, type: "action", label: S.gsLogo, value: own ? S.gsLogoOwn : S.gsLogoDefault, hint: S.gsLogoHint,
      section: S.gsSectionLook });
  }
  return rows;
}

function create(params) {
  const id = params.id;
  let unsub = null;
  let spotsShown = false;           // row “Reset jump points” has already been seen
  let entryTitle = params.title || "";
  let shown = null;                 // entry from the last lib.get (E127: "Logo anpassen" needs image and option)
  return createPageScreen({
    id, title: params.title || S.gsTitle,
    async fetch(_id, early) {
      const detail = await call("lib.get", { id });
      const entry = detail.entry || {};
      entryTitle = entry.title || entryTitle;
      shown = entry;
      const extra = { exe: [], fpsLimits: [], manage: readManage(id) };   // the last branches/DLC/libraries known (the network is asked behind)
      if (exeWorks(entry, startWay(entry, detail.choices || {}))) {
        try { extra.exe = (await call("lib.exeCandidates", { id })).candidates || []; } catch (e) { /* without choice */ }
      }
      try { extra.fpsLimits = (await call("perf.get")).fpsLimits || []; } catch (e) { /* Vorgabe */ }
      // Everything above is local. Branches, DLC and libraries come from Steam (the network, a few seconds, nothing offline): the page is
      // shown first, with the last ones known, and the fresh ones replace them when they arrive.
      const steamManaged = entry.source === "steam" && (detail.choices || {}).aurelia;
      if (steamManaged && early) early({ title: entry.title || params.title, rows: buildRows(entry, detail, { ...extra, keepSpots: spotsShown }) });
      if (steamManaged) {
        try {
          const r = await call("store.manage", { store: "steam", id: String(id).split(":")[1] || "", op: "info" });
          // An offline daemon answers "ok" with no branches and no DLC: that is "nothing known", not "nothing exists", so it never replaces
          // what was cached (the libraries are local and always valid)
          const nothing = !(r && (r.branches || []).length) && !(r && (r.dlc || []).length);
          if (r && r.ok && !(nothing && extra.manage && ((extra.manage.branches || []).length || (extra.manage.dlc || []).length))) {
            extra.manage = { branches: r.branches || [], branch: r.branch || "", dlc: r.dlc || [],
              libraries: (r.libraries || []).map((l) => ({ ...l, current: l.path === r.current })) };
            saveManage(id, extra.manage);
          } else if (r && r.ok && extra.manage) {
            extra.manage = { ...extra.manage, libraries: (r.libraries || []).map((l) => ({ ...l, current: l.path === r.current })) };
          }
        } catch (e) { /* without management (offline): the last known stays */ }
      }
      const rows = buildRows(entry, detail, { ...extra, keepSpots: spotsShown });
      spotsShown = rows.some((r) => r.id === SPOTS_RESET);
      return { title: entry.title || params.title, rows };
    },
    async set(row, value) {
      if (row.id === "exe") {
        const result = await call("install.setExe", { jobId: id, exe: value });
        if (!result || result.ok === false) throw new Error((result && result.message) || S.settingsFailed);
        return undefined;
      }
      if (typeof row.id === "string" && row.id.startsWith("mg_")) {
        const base = { store: "steam", id: String(id).split(":")[1] || "", title: entryTitle };
        const body = row.id === "mg_branch" ? { op: "branch", value }
          : row.id === "mg_move" ? { op: "move", value }
            : { op: "dlc", dlc: Number(row.id.split(":")[1]), enabled: value === "on" };
        const r = await call("store.manage", { ...base, ...body });
        if (!r || r.ok === false) throw new Error((r && r.message) || S.settingsFailed);
        return undefined;
      }
      await call("lib.setOption", { id, key: row.id, value });
      return undefined;
    },
    async action(row) {
      // E109: settings.js opens registered screens from {ui, params}
      if (row && row.id === KEYS_ROW) return { ui: "game-keys", params: { id, title: entryTitle } };
      // E127: back to the hub and adjust there (the screen underneath shows the entry, otherwise the game page)
      if (row && row.id === LOGO_ROW && shown) {
        const entry = shown;
        router.back();
        after("--t-screen", () => adjustLogo(entry));
        return null;
      }
      if (row && row.id === "mg_verify") {
        const r = await call("store.manage", { store: "steam", id: String(id).split(":")[1] || "", title: entryTitle, op: "verify" });
        return { refresh: false, message: (r && r.message) || S.settingsFailed };
      }
      if (!row || row.id !== SPOTS_RESET) return null;
      await call("lib.setOption", { id, key: "pad_spots", value: {} });
      return { refresh: true, message: S.gsPadSpotsResetDone };
    },
    // Images of other entries change nothing on this page
    watch(reload) { unsub = on("lib.changed", (p) => { if (!(p && p.reason === "art")) reload(); }); },
    unwatch() { if (unsub) unsub(); },
  });
}

export default { id: "game-settings", create };
