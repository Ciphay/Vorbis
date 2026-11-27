// Panels of the Control Center (07 section 11.4). Each panel is a description for the
// generic row list (components/rows.js):
//   {empty, hints, keys (keys from sys.state whose change triggers a redraw),
//    events (events after which load runs again), load(), rows(),
//    onSet(row, value), onAction(row), onPress(row, node) -> true, onPad(button, row) -> true}
// ctx: {api (closes the Control Center), entries (Map entryId -> EntryView), fail(e), note(text, title)}
import { h, sizeText } from "../core/dom.js";
import { call, on } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { confirm } from "../components/dialog.js";
import { openPicker } from "../components/picker.js";
import { MOUSE_KEYS } from "./notices.js";
import { askClose, closeConfirmed } from "../components/entry-actions.js";

const ACTIVE_JOBS = new Set(["queued", "running", "finishing", "installing"]);   // installing: installer program (E114)

// Candidates for the start file come with install.progress {state: "needs-choice", candidates}
// and with install.jobs; the event is remembered in case the panel only opens later
const exeChoices = new Map();
on("install.progress", (p) => {
  if (p && p.jobId && p.state === "needs-choice" && Array.isArray(p.candidates)) exeChoices.set(p.jobId, p.candidates);
});

// The on-screen keyboard replaces the Control Center and rebuilds it afterwards: the view of the friends panel is
// stored here beforehand and taken over by the new panel (control-center.js asks resume.friends on build-up)
export const resume = { friends: null };

export function jobActive(job) { return !!job && ACTIVE_JOBS.has(job.state); }

export function jobText(job) {
  switch (job.state) {
    case "running": return fmt(S.jobRunning, { n: Math.round(Number(job.percent) || 0) });
    case "finishing": return S.jobFinishing;
    case "installing": return S.jobInstalling;
    case "needs-choice": return S.jobNeedsChoice;
    case "done": return S.jobDone;
    case "failed": return S.jobFailed;
    case "cancelled": return S.jobCancelled;
    default: return S.jobQueued;
  }
}

// Downloads of the console (E59, E60, sys.state.downloads): Home downloads what the browser hands over
export function downloadActive(d) { return !!d && (d.state === "running" || d.state === "queued"); }
export function downloadText(d) {
  switch (d.state) {
    case "running": {
      const parts = [d.total > 0 ? fmt(S.dlRunning, { n: d.percent, got: sizeText(d.received), total: sizeText(d.total) })
        : sizeText(d.received || 0) || S.dlStarting];
      if (d.speed > 0) parts.push(fmt(S.dlSpeed, { v: sizeText(d.speed) }));
      // Remaining time as with the store downloads (request 2026-10-24)
      const left = Number(d.total) - Number(d.received);
      if (d.speed > 0 && d.total > 0 && left > 0) parts.push(fmt(S.stDlLeft, { t: etaText(left / d.speed) }));
      return parts.join(" · ");
    }
    case "queued": return S.dlQueued;
    case "paused": return d.total > 0 ? fmt(S.dlPaused, { n: d.percent }) : S.dlPausedPlain;
    case "done": return S.jobDone;
    case "failed": return S.jobFailed;
    default: return S.jobCancelled;
  }
}
// Row under a download in the panel: the percentage is already on the bar (2026-10-24)
function downloadDetail(d) {
  if (d.state === "paused") return S.dlPausedPlain;
  if (d.state !== "running" || !(d.total > 0)) return downloadText(d);
  const parts = [fmt(S.stDlAmount, { got: sizeText(d.received) || "0 B", total: sizeText(d.total) })];
  if (d.speed > 0) parts.push(fmt(S.dlSpeed, { v: sizeText(d.speed) }));
  const left = Number(d.total) - Number(d.received);
  if (d.speed > 0 && left > 0) parts.push(fmt(S.stDlLeft, { t: etaText(left / d.speed) }));
  return parts.join(" · ");
}
// Under a store download (E99): from where, how much, how fast, how long still
const DL_NOTES = { ...S.stDlNotes, setup: S.setupDlNote };   // setup: setup assistant (E105)
function etaText(seconds) {
  const m = Math.max(1, Math.ceil((Number(seconds) || 0) / 60));
  return m < 60 ? fmt(S.stEtaMin, { m }) : fmt(S.stEtaHours, { h: Math.floor(m / 60), m: m % 60 });
}
// Proton jobs (E101/E102) run through the same list (store "proton", kind install | repair)
const isProton = (j) => !!j && j.store === "proton";
function storeJobNote(j) {
  const parts = [isProton(j) ? (j.kind === "repair" ? S.protonDlRepair : S.protonDlInstall) : DL_NOTES[j.store] || S.stDlNote];
  if (j.total > 0) parts.push(fmt(S.stDlAmount, { got: sizeText(j.done) || "0 B", total: sizeText(j.total) }));
  if (j.speed > 0) parts.push(fmt(S.dlSpeed, { v: sizeText(j.speed) }));
  if (j.eta > 0) parts.push(fmt(S.stDlLeft, { t: etaText(j.eta) }));
  return parts.join(" · ");
}

// What Cross offers on a download (choice list), depending on state
// Windows program (E93): “Start” runs through Home's launch path (ui.open launch)
// Installer (E114, d.installer: the name says it): “Install” first, “Start” stays behind it
const isExe = (d) => /\.exe$/i.test(String(d.name || ""));

// Downloads that WebKit loads itself (local, E99): pausing, resuming, cancelling and reloading can only be done
// by the console for its own. While it is still running there is nothing to choose (notice instead of list);
// failed or cancelled leaves only “Remove”, finished like any other
function downloadChoices(d) {
  if (d.local === true) {
    if (d.state === "failed" || d.state === "cancelled") return [{ value: "remove", label: S.dlRemove }];
    if (d.state !== "done") return [];
  }
  switch (d.state) {
    case "running": case "queued": return [{ value: "pause", label: S.dlPause }, { value: "cancel", label: S.dlCancel }];
    case "paused": return [{ value: "resume", label: S.dlResume }, { value: "cancel", label: S.dlCancel }];
    case "failed": return [{ value: "resume", label: S.dlRetry }, { value: "remove", label: S.dlRemove }];
    case "cancelled": return [{ value: "resume", label: S.dlAgain }, { value: "remove", label: S.dlRemove }];
    default: return (d.archive || d.installer ? [{ value: "install", label: S.dlInstall }] : [])
      .concat(isExe(d) ? [{ value: "run", label: S.dlRun }] : [], [{ value: "remove", label: S.dlRemove }]);
  }
}

export function artJobText(job) {
  return fmt(S.ccArtJobValue, { done: Number(job.done) || 0, total: Number(job.total) || 0 });
}
export function artJobPercent(job) {
  const total = Number(job.total) || 0;
  return total > 0 ? Math.max(0, Math.min(100, (Number(job.done) || 0) * 100 / total)) : 0;
}

// “just now”, "vor 5 Min.", "vor 3 Std." or the date
function agoText(time) {
  const t = Number(time);
  if (!Number.isFinite(t) || t <= 0) return "";
  const seconds = Date.now() / 1000 - t;
  if (seconds < 90) return S.agoNow;
  if (seconds < 3600) return fmt(S.agoMinutes, { n: Math.round(seconds / 60) });
  if (seconds < 86400) return fmt(S.agoHours, { n: Math.round(seconds / 3600) });
  return new Date(t * 1000).toLocaleDateString(S.locale, { day: "numeric", month: "long" });
}

export const PANELS = {
  // ---------------------------------------------------------------- running games and apps
  switcher: (ctx) => ({
    empty: S.ccSwitcherEmpty,
    hints: [["btn-cross", S.ccSwitchTo], ["btn-square", S.ccCloseApp]],
    keys: ["running", "foreground"],
    rows: () => (store.state.running || []).map((run) => {
      const front = run.entryId === (store.state.foreground || store.state.starting);
      return {
        id: run.entryId, type: "action", label: run.title, closing: !!run.closing, front,
        note: run.closing ? (run.syncing ? S.syncing : S.closing) : run.launching ? S.ccStarting : front ? S.ccInFront : (run.frozen ? S.ccPaused : S.ccRunning),
        art: ctx.entries.get(run.entryId) || { id: run.entryId, title: run.title, kind: run.kind === "game" || run.kind === "emulator" ? "game" : "app", art: {} },
      };
    }),
    onAction: async (row) => {
      if (row.closing) return;
      // Front: just close the Control Center (back to the game). Otherwise: bring to front.
      if (!row.front) { try { await call("app.focus", { id: row.id, explicit: true }); } catch (e) { ctx.fail(e); return; } }
      ctx.api.close();
    },
    onPad: (button, row) => {
      if ((button !== "square" && button !== "options") || !row) return false;
      if (row.closing) return true;
      // E141: as in Home (askClose): with the core's sentence if closing would cancel something (download in the App Store)
      askClose({ id: row.id, title: row.label, kind: "app" })
        .then((asked) => { if (asked) closeConfirmed(row.id, asked).catch(ctx.fail); });
      return true;
    },
  }),

  // ---------------------------------------------------------------- Notifications
  notifications: (ctx) => {
    let items = [];
    const clear = async () => {
      try { await call("notify.clear"); items = []; } catch (e) { ctx.fail(e); }
    };
    return {
      empty: S.ccNotifyEmpty,
      hints: [["OPTIONS", S.ccNotifyClear]],
      keys: ["notifications"],
      // If a new one arrives while the list is open: fetch anew (fetching counts as read)
      reloadOn: (state) => (state.notifications || 0) > 0,
      load: async () => { items = ((await call("notify.list")) || {}).items || []; },
      rows: () => [
        ...items.map((n) => ({
          id: "n:" + n.id, type: "info", label: n.title || n.body || "", note: n.title ? (n.body || "") : "",
          value: agoText(n.time), icon: n.icon && document.getElementById(n.icon) ? n.icon : "bell",
        })),
        ...(items.length ? [{ id: "clear", type: "action", label: S.ccNotifyClear, icon: "trash" }] : []),
      ],
      onAction: clear,
      onPad: (button) => {
        if (button !== "options" || !items.length) return false;
        clear().then(ctx.refresh);
        return true;
      },
    };
  },

  // ---------------------------------------------------------------- Installations, loading images
  downloads: (ctx) => {
    let known = [];               // last answer of install.jobs (including recently finished ones)
    // Only what is running or needs a choice. Finished installations are not listed here (request
    // 2026-10-18: they could not be removed); their result arrives as a notification (wiring_install._done)
    const merged = () => {
      const live = store.state.jobs || [];
      const out = known.map((job) => ({ ...job, ...(live.find((j) => j.id === job.id) || {}) }));
      for (const job of live) if (!out.some((j) => j.id === job.id)) out.unshift(job);
      for (const job of out) if (!(job.candidates && job.candidates.length) && exeChoices.has(job.id)) job.candidates = exeChoices.get(job.id);
      // What is still running or needs a choice is at the top
      const rank = (j) => (j.state === "needs-choice" ? 0 : jobActive(j) ? 1 : 2);
      return out.filter((j) => rank(j) < 2).sort((a, b) => rank(a) - rank(b) || (Number(b.created) || 0) - (Number(a.created) || 0));
    };
    const cancel = (row) => {
      confirm({ title: S.ccJobCancelTitle, text: fmt(S.ccJobCancelText, { title: row.label }), ok: S.ccJobCancelOk, cancel: S.ccJobKeep })
        .then(async (yes) => {
          if (!yes) return;
          try {
            const result = await call("install.cancel", { jobId: row.id });
            if (result && result.ok === false) ctx.fail({ message: result.message });
          } catch (e) { ctx.fail(e); }
        });
    };
    // A Steam download of the store (Aurelia): Cross offers pause or resume, and cancel (which deletes what was downloaded, after confirming).
    // Returns false for the rest (launchers, Proton, setup, an uninstall running), which keep their own handling.
    const steamJobMenu = (row, node) => {
      const j = row.storeJob;
      if (j.store !== "steam" || isProton(j) || j.state === "removing" || j.state === "cancelling" || j.state === "pausing") return false;
      const paused = j.state === "paused";
      const canPause = !paused && (!j.kind || j.kind === "install" || j.kind === "update");
      const options = [paused ? { value: "resume", label: S.dlResume } : canPause ? { value: "pause", label: S.dlPause } : null,
        { value: "cancel", label: S.dlCancel }].filter(Boolean);
      openPicker({ options, value: undefined, anchor: node, within: node.closest(".cc-panel-body") }).then(async (what) => {
        if (what === undefined) return;
        if (what === "pause" || what === "resume") {
          const r = await call("store." + what, { store: j.store, id: j.id });
          if (r && r.ok === false) ctx.note(r.message || S.errorGeneric, row.label);
          return;
        }
        // An update, a verification or a move keeps the game; only an install that never finished loses what it downloaded
        const keepsGame = !!j.kind && j.kind !== "install";
        const ask = keepsGame ? [S.stCancelUpdateTitle, S.stCancelUpdateText] : [S.stCancelTitle, S.stCancelText];
        const yes = await confirm({ title: ask[0], text: fmt(ask[1], { title: row.label }), ok: S.stCancelOk, cancel: S.stKeep });
        if (!yes) return;
        const r = await call("store.cancel", { store: j.store, id: j.id });
        if (r && r.ok === false) ctx.note(r.message || S.errorGeneric, row.label);
      }).catch(ctx.fail);
      return true;
    };
    // Cross on a download (E60): pause, resume, cancel, remove, install
    const downloadMenu = async (row, node) => {
      const d = row.download;
      const options = downloadChoices(d);
      if (!options.length) { if (d.local === true) ctx.note(S.dlLocalBusyNote, d.name || S.unknown); return; }
      const what = await openPicker({ options, value: undefined, anchor: node, within: node.closest(".cc-panel-body") });
      if (what === undefined) return;
      if (what === "run") {
        // Entry in the library (existing or new, own prefix), then Home starts it
        try {
          const r = await call("files.run", { path: d.path });
          if (!r || r.ok === false) { ctx.note((r && r.message) || S.dlFailed, d.name); return; }
          await call("ui.open", { screen: "launch", params: { id: r.id } });
        } catch (e) { ctx.fail(e); }
        return;
      }
      if (what === "install") {
        // Archive or installer: the installer check in Home (ui.open, like “Install game”)
        call("ui.open", { screen: "install-check", params: { path: d.path, name: d.name } }).catch(ctx.fail);
        return;
      }
      try {
        const result = await call("downloads." + what, { id: d.id });
        if (result && result.ok === false) ctx.note(result.message || S.dlFailed, d.name);
      } catch (e) { ctx.fail(e); }
    };
    // Choose start file (job in state needs-choice): candidates from install.jobs
    const choose = async (row, node) => {
      const options = (row.job.candidates || []).map((c) => ({ value: c.path, label: c.path, note: (c.why || []).join(" · ") }));
      if (!options.length) { ctx.note(row.job.message || S.ccJobChoiceNone, row.label); return; }
      // Keep it in the panel beneath its title (centered on the row, the list covered the title)
      const exe = await openPicker({ options, value: undefined, anchor: node, within: node.closest(".cc-panel-body") });
      if (exe === undefined) return;
      try {
        const result = await call("install.setExe", { jobId: row.id, exe });
        if (result && result.ok === false) ctx.fail({ message: result.message });
        else ctx.note(fmt(S.ccJobChoiceDone, { title: row.label }), S.ccDownloads);
      } catch (e) { ctx.fail(e); }
    };
    return {
      empty: S.ccDownloadsEmpty,
      keys: ["jobs", "art_job", "downloads", "store_jobs"],
      events: ["install.done", "install.purgeDone"],
      // install.jobs also names what the state list does not know (candidates, finished ones)
      reloadOn: (state) => (state.jobs || []).some((j) => !known.some((k) => k.id === j.id) || j.state === "needs-choice"),
      load: async () => {
        try { known = ((await call("install.jobs")) || {}).jobs || []; } catch (e) { known = []; }
      },
      rows: () => {
        const rows = merged().map((job) => {
          const base = { id: job.id, label: job.title || S.unknown, job, icon: "archive" };
          if (job.state === "needs-choice") return { ...base, type: "action", value: jobText(job), hint: job.message || "" };
          return { ...base, type: "progress", value: Number(job.percent) || 0, valueText: jobText(job), busy: job.state !== "running", note: job.file || "" };
        });
        // Browser downloads: running ones on top, finished archives can be installed right away
        const dls = [...(store.state.downloads || [])].sort((a, b) => Number(downloadActive(b)) - Number(downloadActive(a)));
        for (const d of dls) {
          const base = { id: "dl:" + d.id, label: d.name || S.unknown, icon: "download", download: d };
          // If WebKit loads it itself (local), “Downloading in browser” is shown instead of “Press Cross to resume” (E99).
          // Only the percentage on the right: the file name needs the space, everything else is below (2026-10-24)
          const pct = d.total > 0 ? fmt(S.dlPercent, { n: d.percent || 0 }) : "";
          const below = (origin) => [downloadDetail(d), origin].join(" · ");
          if (downloadActive(d)) rows.push({ ...base, type: "progress", value: d.percent || 0, valueText: pct, busy: !(d.total > 0) || d.state === "queued", note: below(d.local === true ? S.dlLocalNote : S.dlFromBrowser) });
          else if (d.state === "paused") rows.push({ ...base, type: "progress", value: d.percent || 0, valueText: pct, note: below(d.local === true ? S.dlLocalNote : S.dlPausedNote) });
          else if (d.state === "done" && (d.archive || d.installer)) rows.push({ ...base, type: "action", value: S.dlInstall, hint: d.path || "" });
          else if (d.state === "done" && isExe(d)) rows.push({ ...base, type: "action", value: S.dlRun, hint: d.path || "" });
          else rows.push({ ...base, type: "action", value: downloadText(d), hint: d.state === "done" ? d.path || "" : d.error || "" });
        }
        // Store (E68): Steam downloads invisibly, the launchers (E94) after confirmation; Cross cancels (with confirmation)
        for (const j of [...(store.state.store_jobs || [])].reverse()) {
          rows.unshift({ id: "st:" + j.id, type: "progress", label: j.title || S.unknown, value: Number(j.percent) || 0,
            valueText: j.percent ? fmt(S.stJobPercent, { text: j.text, n: j.percent }) : j.text, busy: !j.percent, note: storeJobNote(j),
            icon: isProton(j) ? "update" : "store", storeJob: j,
            hint: isProton(j) ? fmt(j.kind === "repair" ? S.protonDlRepairHint : S.protonDlHint, { title: j.title || S.unknown }) : undefined });
        }
        const art = store.state.art_job;
        if (art) rows.unshift({ id: "_art", type: "progress", label: S.ccArtJob, value: artJobPercent(art), valueText: artJobText(art), icon: "download" });
        return rows;
      },
      // Cross: choose start file or cancel the running installation (with confirmation);
      // loading the images is display only
      onPress: (row, node) => {
        if (row.job && row.job.state === "needs-choice") choose(row, node);
        else if (row.job && jobActive(row.job)) cancel(row);
        else if (row.download) downloadMenu(row, node);
        else if (row.storeJob && steamJobMenu(row, node)) return true;
        else if (row.storeJob) {
          const j = row.storeJob;
          // E99: an uninstall runs to the end; an update aborts differently than a download.
          // A refusal by the core (ok: false) used to stay silent
          if (j.state === "removing") { ctx.note(S.stUninstallNoCancel, row.label); return true; }
          const update = j.kind === "update";
          // Proton: what was downloaded stays for the next attempt, nothing goes to the trash
          // Setup (E105, confirmation D2): finished work stays installed, default “Keep installing”
          const setup = j.store === "setup";
          const ask = isProton(j)
            ? (j.kind === "repair" ? [S.protonCancelRepairTitle, S.protonCancelRepairText] : [S.protonCancelTitle, S.protonCancelText])
            : setup ? [S.setupCancelTitle, S.setupCancelText]
            : (update ? [S.stCancelUpdateTitle, S.stCancelUpdateText] : [S.stCancelTitle, S.stCancelText]);
          confirm({ title: ask[0], text: fmt(ask[1], { title: row.label }), ok: setup ? S.setupCancelOk : S.stCancelOk, cancel: setup ? S.setupCancelKeep : S.stKeep })
            .then((yes) => (yes ? call("store.cancel", { store: j.store, id: j.id }) : null))
            .then((r) => { if (r && r.ok === false) ctx.note(r.message || S.errorGeneric, row.label); })
            .catch(ctx.fail);
        }
        return true;
      },
    };
  },

  // ---------------------------------------------------------------- Sound
  sound: (ctx) => {
    let audio = { level: 0, muted: false, sink: "", sinks: [], available: true };
    let loaded = false;
    return {
      keys: ["volume"],
      load: async () => { audio = { ...audio, ...((await call("audio.get")) || {}) }; loaded = true; },
      // Volume or mute changed elsewhere (remote, settings): follow along
      onState: (state) => {
        const v = state.volume || {};
        if (typeof v.level === "number") audio.level = v.level;
        if (typeof v.muted === "boolean") audio.muted = v.muted;
        if (v.sink && v.sink !== audio.sink) {
          audio.sink = v.sink;
          audio.sinks = (audio.sinks || []).map((s) => ({ ...s, active: s.id === v.sink }));
        }
      },
      rows: () => {
        if (!loaded) return [];
        if (audio.available === false) return [{ id: "none", type: "info", label: S.ccSoundNone, enabled: false }];
        const sinks = audio.sinks || [];
        const active = sinks.find((s) => s.active) || sinks.find((s) => s.id === audio.sink);
        return [
          { id: "level", type: "slider", label: S.ccVolume, value: audio.level, min: 0, max: 100, step: 5, unit: "%", icon: audio.muted ? "sound-off" : "sound" },
          { id: "muted", type: "toggle", label: S.ccMute, value: !!audio.muted },
          { id: "sink", type: "select", label: S.ccSink, value: active ? active.id : audio.sink, options: sinks.map((s) => ({ value: s.id, label: s.label || s.id })), enabled: sinks.length > 0, note: sinks.length ? "" : S.ccSinkNone },
        ];
      },
      onSet: async (row, value) => {
        if (row.id === "level") { audio.level = value; await call("audio.setVolume", { level: value }); }
        else if (row.id === "muted") { audio.muted = value; await call("audio.setMuted", { muted: value }); }
        else if (row.id === "sink") {
          await call("audio.setSink", { id: value });
          audio.sink = value;
          audio.sinks = (audio.sinks || []).map((s) => ({ ...s, active: s.id === value }));
        }
        ctx.refresh();
      },
    };
  },

  // ---------------------------------------------------------------- Microphone (07 11.4: input device, mute, level)
  // The rows are those of the audio.mic settings page (core: settings/audio.py); changes go
  // through settings.set as there. That way there is one place that knows the microphone.
  mic: (ctx) => {
    let rows = null;
    return {
      events: ["settings.changed"],
      load: async () => {
        const page = (await call("settings.page", { id: "audio.mic" })) || {};
        rows = Array.isArray(page.rows) ? page.rows : [];
      },
      rows: () => (rows === null ? [] : rows.length ? rows : [{ id: "none", type: "info", label: S.ccMicNone, enabled: false }]),
      onSet: async (row, value) => {
        const result = (await call("settings.set", { id: row.id, value })) || {};
        // Error as an exception: the row jumps back to the old value, the panel reports the core's sentence
        if (result.error) throw new Error(result.message || S.settingsFailed);
        if (Array.isArray(result.rows) && (!result.rows_page || result.rows_page === "audio.mic")) { rows = result.rows; ctx.refresh(); }
      },
    };
  },

  // ---------------------------------------------------------------- Friends (Steam via aurelia watch)
  // Views: list -> friend -> chat | profile. Circle first goes back one view (spec.back), then it closes the panel.
  friends: (ctx) => {
    // The marker stays until the timer in ask() (do not delete on read): if the Control Center builds the panel
    // a second time, it too should stand in the same place
    let view = resume.friends ? { ...resume.friends } : { kind: "list" };
    let data = { ok: true, ready: false, online: true, friends: [], requests: [], invites: [] };
    // Fetch text via the on-screen keyboard; the panel then returns in the same place
    const ask = async (title, keep) => {
      resume.friends = keep;
      const { askText } = await import("../components/osk-input.js");
      let text = "";
      // Delete only your own marker after a while: an earlier timer would otherwise clear the next input's
      // marker, and the Control Center would then come back without the friends panel
      try { text = await askText({ title }); } finally { setTimeout(() => { if (resume.friends === keep) resume.friends = null; }, 4000); }
      return text;
    };
    const joinInvite = async (id) => {
      const r = await call("friends.joinInvite", { id });
      if (!r || r.ok === false) { ctx.fail({ message: (r && r.message) || S.errorGeneric }); return; }
      try { await call("app.launch", { id: r.entryId }); ctx.api.close(); } catch (e) { ctx.fail(e); }
    };
    const inviteOf = (id) => (data.invites || []).find((i) => i.id === id);
    let msgs = [];
    const back = { id: "_back", type: "action", label: S.ccFriendsBack, icon: "chevron" };
    const stateText = (f) => (f.gameId ? (f.game || S.ccFriendsPlaying) : f.state ? (f.status || S.ccFriendsOnline) : S.ccFriendsOffline);
    const timeText = (t) => (t ? new Date(t * 1000).toLocaleTimeString(S.locale, { hour: "2-digit", minute: "2-digit" }) : "");
    const reloadChat = async () => {
      const r = await call("friends.history", { id: view.friend.id });
      if (r && r.ok === false) { ctx.fail({ message: r.message }); msgs = []; return; }
      msgs = (r && r.messages) || [];
    };
    const result = (r, fallback) => {
      if (r && r.ok === false) ctx.fail({ message: r.message || fallback });
      else if (r && r.message) ctx.note(r.message, S.ccFriends);
    };
    return {
      empty: S.ccFriendsEmpty,
      hints: [["btn-cross", S.ccFriendsSelect], ["btn-circle", S.ccFriendsBack]],
      keys: ["friends"],
      events: ["friends.changed", "friends.message"],
      load: async () => {
        data = (await call("friends.list")) || data;
        if (view.kind === "chat") await reloadChat();
      },
      back: () => {
        if (view.kind === "list") return false;
        view = view.kind === "friend" ? { kind: "list" } : { kind: "friend", friend: view.friend };
        return true;
      },
      rows: () => {
        if (view.kind === "friend") {
          const f = (data.friends || []).find((x) => x.id === view.friend.id) || view.friend;
          view.friend = f;
          return [back,
            ...(inviteOf(f.id) ? [{ id: "invite", type: "action", label: S.ccFriendsAcceptInvite, icon: "play" }] : []),
            { id: "chat", type: "action", label: S.ccFriendsChat, icon: "chat", value: f.unread ? String(f.unread) : "" },
            ...(f.joinable ? [{ id: "join", type: "action", label: S.ccFriendsJoin, icon: "play", note: f.game || "" }] : []),
            { id: "profile", type: "action", label: S.ccFriendsProfile, icon: "user" },
            { id: "remove", type: "action", label: S.ccFriendsRemove, icon: "trash" }];
        }
        if (view.kind === "chat") {
          return [back,
            ...(inviteOf(view.friend.id) ? [{ id: "invite", type: "action", label: S.ccFriendsAcceptInvite, icon: "play" }] : []),
            { id: "write", type: "action", label: S.ccFriendsWrite, icon: "keyboard" },
            ...msgs.slice().reverse().map((m, i) => ({ id: "m:" + i, type: "info", label: m.text,
              value: (m.self ? S.ccFriendsYou : view.friend.name) + " · " + timeText(m.time), enabled: true }))];
        }
        if (view.kind === "profile") {
          return [back, ...(view.rows || []).map((r, i) => ({ id: "p:" + i, type: "info", label: r.label, value: r.value }))];
        }
        const out = [];
        out.push({ id: "me", type: "action", label: S.ccFriendsMyStatus, value: data.online ? S.ccFriendsOnline : S.ccFriendsInvisible, icon: "user" });
        out.push({ id: "add", type: "action", label: S.ccFriendsAdd, icon: "friends" });
        if (!data.ready) out.push({ id: "_wait", type: "info", label: S.ccFriendsConnecting, enabled: false });
        if ((data.invites || []).length) {
          out.push({ id: "_s_inv", type: "section", label: S.ccFriendsInvites });
          for (const i of data.invites) out.push({ id: "i:" + i.id, type: "action", label: i.name, icon: "play", note: i.game ? fmt(S.ccFriendsInviteTo, { game: i.game }) : S.ccFriendsInviteNote });
        }
        if ((data.requests || []).length) {
          out.push({ id: "_s_req", type: "section", label: S.ccFriendsRequests });
          for (const r of data.requests) out.push({ id: "r:" + r.id, type: "action", label: r.name, icon: "friends" });
        }
        const groups = [[S.ccFriendsPlayingNow, (f) => f.gameId], [S.ccFriendsOnline, (f) => !f.gameId && f.state], [S.ccFriendsOffline, (f) => !f.gameId && !f.state]];
        for (const [title, test] of groups) {
          const list = (data.friends || []).filter(test);
          if (!list.length) continue;
          out.push({ id: "_s_" + title, type: "section", label: title });
          for (const f of list) out.push({ id: "f:" + f.id, type: "action", label: f.name, note: stateText(f), value: f.unread ? "● " + f.unread : "" });
        }
        return out;
      },
      onAction: async (row) => {
        const node = nav.current;
        if (row.id === "_back") { view = view.kind === "friend" ? { kind: "list" } : { kind: "friend", friend: view.friend }; return; }
        if (view.kind === "friend") {
          const f = view.friend;
          if (row.id === "invite") { await joinInvite(f.id); return; }
          if (row.id === "chat") { view = { kind: "chat", friend: f }; msgs = []; await reloadChat(); return; }
          if (row.id === "join") {
            const r = await call("friends.join", { id: f.id });
            if (!r || r.ok === false) { ctx.fail({ message: (r && r.message) || S.errorGeneric }); return; }
            try { await call("app.launch", { id: r.entryId }); ctx.api.close(); } catch (e) { ctx.fail(e); }
            return;
          }
          if (row.id === "profile") {
            const r = await call("friends.profile", { id: f.id });
            if (!r || r.ok === false) { ctx.fail({ message: (r && r.message) || S.errorGeneric }); return; }
            view = { kind: "profile", friend: f, rows: r.rows || [] };
            return;
          }
          if (row.id === "remove") {
            const yes = await confirm({ title: fmt(S.ccFriendsRemoveTitle, { name: f.name }), text: S.ccFriendsRemoveText, ok: S.ccFriendsRemove, cancel: S.cancel });
            if (!yes) return;
            result(await call("friends.remove", { id: f.id }));
            view = { kind: "list" };
            data = (await call("friends.list")) || data;
          }
          return;
        }
        if (view.kind === "chat") {
          if (row.id === "invite") { await joinInvite(view.friend.id); return; }
          if (row.id !== "write") return;
          const text = await ask(fmt(S.ccFriendsWriteTo, { name: view.friend.name }), { kind: "chat", friend: view.friend });
          if (!text || !String(text).trim()) return;
          const r = await call("friends.send", { id: view.friend.id, text: String(text) });
          if (r && r.ok === false) ctx.fail({ message: r.message }); else await reloadChat();
          return;
        }
        if (view.kind !== "list") return;
        if (row.id === "me") { data.online = !data.online; await call("friends.setOnline", { online: data.online }); return; }
        if (row.id === "add") {
          const query = await ask(S.ccFriendsAddTitle, { kind: "list" });
          if (!query || !String(query).trim()) return;
          result(await call("friends.add", { query: String(query) }));
          return;
        }
        if (String(row.id).startsWith("i:")) { await joinInvite(String(row.id).slice(2)); return; }
        if (String(row.id).startsWith("r:")) {
          const id = String(row.id).slice(2);
          const what = await openPicker({ options: [{ value: "accept", label: S.ccFriendsAccept }, { value: "decline", label: S.ccFriendsDecline }],
            value: undefined, anchor: node, within: node && node.closest(".cc-panel-body") });
          if (what === undefined) return;
          result(await call(what === "accept" ? "friends.accept" : "friends.decline", { id }));
          data = (await call("friends.list")) || data;
          return;
        }
        if (String(row.id).startsWith("f:")) {
          const f = (data.friends || []).find((x) => x.id === String(row.id).slice(2));
          if (f) view = { kind: "friend", friend: f };
        }
      },
    };
  },

  // ---------------------------------------------------------------- Discord (E139)
  // From sys.state.discord {enabled, installed, running, background, front, keys}. Discord does not reveal its state:
  // the rows toggle (key binding the user enters in Discord) and never say "muted" or "on". The key only fires
  // once the Control Center is closed and the app keeps running in front; the core then shows the brief confirmation.
  discord: (ctx) => ({
    keys: ["discord", "foreground"],
    rows: () => {
      const d = store.state.discord || {};
      const keys = d.keys || {};
      if (d.installed === false) return [{ id: "missing", type: "info", label: S.ccDiscordMissing, enabled: false }];
      const out = [];
      if (d.running) {
        const front = !!store.state.foreground;
        out.push({ id: "mute", type: "action", label: S.ccDiscordMute, icon: "mic-off", enabled: front,
          hint: front ? fmt(S.ccDiscordMuteHint, { keys: keys.mute || "" }) : S.ccDiscordNoApp });
        out.push({ id: "deafen", type: "action", label: S.ccDiscordDeafen, icon: "sound-off", enabled: front,
          hint: front ? fmt(S.ccDiscordDeafenHint, { keys: keys.deafen || "" }) : "" });
      }
      out.push({ id: "open", type: "action", label: d.running ? S.ccDiscordOpen : S.ccDiscordStart, icon: "chat", hint: S.ccDiscordOpenHint });
      return out;
    },
    onAction: async (row) => {
      if (row.id === "open") await call("discord.open", {});
      else await call("discord.key", { what: row.id });
      ctx.api.close();
    },
  }),

  // ---------------------------------------------------------------- TV (E142)
  // tv.state {reachable, on, name, inputs: [{port, name, state, pc}], current, hdmi_keys, wol, error?} (connects only
  // now; afterwards the connection stays open briefly, so the keys react immediately). Volume and mute only toggle:
  // Vorbis OS does not know the level. “Input” opens the list of inputs with names, “This PC” and the
  // active one (without “Detect inputs precisely” HDMI 1 to 4) and the input menu; so all rows fit in the panel.
  // The list shows errors as an overlay (onError).
  tv: (ctx) => {
    let st = null;
    const inputLabel = (input) => fmt(S.ccTvHdmi, { n: input.port }) + (input.name ? " · " + input.name : "");
    const inputNote = (input) => [input.pc ? S.ccTvThisPc : "", st.current === input.port ? S.ccTvActive
      : input.state === "disconnected" ? S.ccTvUnplugged : ""].filter(Boolean).join(" · ");
    return {
      load: async () => { st = await call("tv.state", {}); },
      rows: () => {
        if (!st) return [];
        if (!st.reachable) {
          const out = [{ id: "unreachable", type: "info", label: S.ccTvUnreachable, hint: st.error || "", enabled: false }];
          if (st.wol) out.push({ id: "on", type: "action", label: S.ccTvOn, icon: "power" });
          return out;
        }
        const inputs = st.inputs || [];
        const current = inputs.find((i) => i.port === st.current);
        return [
          { id: "vol-down", type: "action", label: S.ccTvVolDown, icon: "sound", hint: S.ccTvVolumeHint },
          { id: "vol-up", type: "action", label: S.ccTvVolUp, icon: "sound" },
          { id: "mute", type: "action", label: S.ccTvMute, icon: "sound-off" },
          { id: "input", type: "select", label: S.ccTvInputs, icon: "tv", value: current ? current.port : null,
            note: current ? "" : S.ccTvPick, hint: st.hdmi_keys ? S.ccTvKeysHint : "",
            options: [...inputs.map((i) => ({ value: i.port, label: inputLabel(i), note: inputNote(i) })),
              { value: "menu", label: S.ccTvMenu, note: S.ccTvMenuHint }] },
          st.on === false ? { id: "on", type: "action", label: S.ccTvOn, icon: "power" }
            : { id: "off", type: "action", label: S.ccTvOff, icon: "power" },
        ];
      },
      onSet: async (row, value) => {
        if (row.id !== "input") return;
        if (value === "menu") { await call("tv.input", { menu: true }); ctx.api.close(); return; }
        const port = Number(value);
        await call("tv.input", { port });
        st.current = port;
        // Another device is now visible: the Control Center has nothing more to do there
        if (!(st.inputs || []).some((i) => i.port === port && i.pc)) ctx.api.close(); else ctx.refresh();
      },
      onAction: async (row) => {
        const keys = { "vol-down": "volume_down", "vol-up": "volume_up", mute: "mute" };
        if (keys[row.id]) { await call("tv.key", { what: keys[row.id] }); return; }
        if (row.id === "off") { await call("tv.power", { on: false }); st.on = false; ctx.api.close(); return; }
        if (row.id === "on") { await call("tv.power", { on: true }); st = await call("tv.state", {}); }
      },
    };
  },

  // ---------------------------------------------------------------- Controller
  accessories: (ctx) => {
    let offs = [];                // Bluetooth devices that can be switched off: {id, name, hint}
    return {
      empty: S.ccPadsEmpty,
      keys: ["pads"],
      events: ["settings.changed"],
      // "Controller ausschalten" is only offered if the settings offer it for a connected device
      // (row accessories.bt.disconnect:<MAC> on the device's page, docs/RPC.md),
      // and only for devices currently registered as controller (same name): a
      // Bluetooth headset does not belong here
      load: async () => {
        const found = [];
        const padNames = (store.state.pads || []).map((p) => String(p.name || "").toLowerCase()).filter(Boolean);
        const isPad = (name) => { const n = String(name || "").toLowerCase(); return !!n && padNames.some((p) => p.includes(n) || n.includes(p)); };
        try {
          const page = padNames.length ? await call("settings.page", { id: "accessories.bluetooth" }) : null;
          const devices = ((page && page.rows) || []).filter((r) => r.type === "page" && String(r.page || "").startsWith("accessories.bt.device:") && isPad(r.label)).slice(0, 6);
          for (const dev of devices) {
            const sub = await call("settings.page", { id: dev.page });
            const off = ((sub && sub.rows) || []).find((r) => String(r.id).startsWith("accessories.bt.disconnect:") && r.enabled !== false);
            if (off) found.push({ id: off.id, name: dev.label, hint: off.hint || "" });
          }
        } catch (e) { /* without the rows for switching off */ }
        offs = found;
      },
      rows: () => [
        ...(store.state.pads || []).map((pad) => ({
          id: "pad:" + pad.id, type: "info", label: pad.name || S.unknown, icon: "gamepad",
          value: pad.battery === null || pad.battery === undefined ? S.ccPadWired : fmt(pad.charging ? S.ccPadCharging : S.ccPadBattery, { n: Math.round(pad.battery) }),
        })),
        ...offs.map((off) => ({ id: off.id, type: "action", label: fmt(S.ccPadOff, { name: off.name }), icon: "power", hint: off.hint })),
      ],
      onAction: async (row) => {
        const result = await call("settings.action", { id: row.id });
        // The core asks itself for confirm-action (docs/RPC.md); after “Cancel” the row stays
        if (result && result.cancelled) return;
        if (result && result.error) { ctx.fail({ message: result.message }); return; }
        if (result && result.message) ctx.note(result.message, S.ccAccessories);
        offs = offs.filter((o) => o.id !== row.id);
      },
    };
  },

  // ---------------------------------------------------------------- Performance
  performance: (ctx) => {
    let perf = null;
    const overlayLabel = { off: S.perfOff, fps: S.perfFps, bar: S.perfCompact, detailed: S.perfFull };
    const resLabel = { native: S.optNative };
    return {
      load: async () => { perf = await call("perf.get"); },
      rows: () => {
        if (!perf) return [];
        const rows = [];
        // only what takes effect here (perf.get: overlayAvailable, limitAvailable)
        if (perf.overlayAvailable && Array.isArray(perf.overlays) && perf.overlays.length) {
          // perf.set overlay is the global setting (unlike the frame rate below): that is what
          rows.push({ id: "overlay", type: "select", label: S.ccPerfOverlay, value: perf.overlay, hint: S.ccPerfOverlayHint,
            options: perf.overlays.map((v) => ({ value: v, label: overlayLabel[v] || String(v) })) });
        }
        if (perf.limitAvailable && Array.isArray(perf.fpsLimits) && perf.fpsLimits.length) {
          rows.push({ id: "fpsLimit", type: "select", label: S.ccPerfFps, value: Number(perf.fpsLimit) || 0, hint: perf.appActive ? S.ccPerfFpsHint : S.ccPerfFpsIdle,
            options: perf.fpsLimits.map((n) => ({ value: n, label: n ? fmt(S.optFps, { n }) : S.optNoLimit })) });
        }
        if (Array.isArray(perf.resolutions) && perf.resolutions.length) {
          rows.push({ id: "resolution", type: "select", label: S.ccPerfRes, value: perf.resolution, hint: S.ccPerfResHint,
            options: perf.resolutions.map((v) => ({ value: v, label: resLabel[v] || String(v) })) });
        }
        if (perf.refresh) rows.push({ id: "refresh", type: "info", label: S.ccPerfRefresh, value: fmt(S.ccPerfHz, { n: perf.refresh }) });
        // OptiScaler (E118): only if the game in front was started with it (running[].optiscaler)
        const front = (store.state.running || []).find((r) => r.entryId === store.state.foreground);
        if (front && front.optiscaler) rows.push({ id: "optiscaler", type: "action", label: S.ccOpti, hint: S.ccOptiHint, icon: "gamepad" });
        return rows;
      },
      onSet: async (row, value) => {
        perf = { ...perf, [row.id]: value, ...((await call("perf.set", { [row.id]: value })) || {}) };
        ctx.refresh();
      },
      // The key only comes once the Control Center is closed and the game keeps running (shell.optiscaler_menu)
      onAction: async () => { await call("app.optiscaler", {}); ctx.api.close(); },
    };
  },

  // ---------------------------------------------------------------- Mouse mode (triangle on the icon)
  // Switch and below it the key mapping as a fixed table (not focusable: only for reading)
  mouse: () => ({
    keys: ["mouseMode"],
    rows: () => [{ id: "on", type: "toggle", label: S.ccMouse, value: !!store.state.mouseMode, hint: S.ccMouseHint }],
    onSet: async (row, value) => { await call("mouse.set", { on: !!value }); },
    footer: () => h("div.cc-legend",
      h("div.row-section", { text: S.ccMouseKeys }),
      MOUSE_KEYS.map(([key, does]) => h("div.cc-legend-row", h("span.cc-legend-key", { text: S[key] }), h("span.cc-legend-do", { text: S[does] })))),
  }),
};
