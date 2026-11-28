// The system installer (ISO live session), built from the pieces of the setup wizard (screens/setup.js: stepScreen, rows, buttons, dialogs).
//   osi-controller    Connect your controller (the first start has none paired): Bluetooth or USB, or go on with mouse and keyboard
// Screens, in this order (a run shares its choices through params.flow; the steps replace each other with router.replace):
//   osi-language   1  Language (and keyboard, time zone that follow from it)
//   osi-network    2  Connection (Wi-Fi settings of the console); the install downloads the packages
//   osi-disk       3  Which disk
//   osi-type       4  Whole disk or next to the existing system; btrfs or ext4
//   osi-account    5  User name, password, computer name (on-screen keyboard)
//   osi-summary    6  What will happen; "Install" (asks again before erasing a disk)
//   osi-progress      Steps with progress (osinstall.progress / osinstall.done)
//   osi-done          Restart, or what went wrong
// Backend: wiring_osinstall.py (RPC osinstall.*). Nothing is written to a disk without the confirmation on osi-summary.
import { h, icon } from "../core/dom.js";
import { call, on } from "../core/bridge.js";
import { router } from "../core/router.js";
import { store } from "../core/store.js";
import { sound } from "../core/sound.js";
import { S, fmt } from "../core/strings.js";
import { confirm, dialog } from "../components/dialog.js";
import { toast } from "../components/toast.js";
import { askText } from "../components/osk-input.js";
import { stepScreen, screenOf, isTop, openNetwork } from "./setup.js";

const TOTAL = 6;
const STEP = { "osi-language": 1, "osi-network": 2, "osi-disk": 3, "osi-type": 4, "osi-account": 5, "osi-summary": 6 };
const ORDER = ["osi-language", "osi-network", "osi-disk", "osi-type", "osi-account", "osi-summary"];
const CRUMB = { total: TOTAL, crumbText: S.osiCrumb, name: S.osiName };
const GB = 1000 * 1000 * 1000;

function flowOf(params) {
  if (!params.flow || typeof params.flow !== "object") {
    params.flow = { language: "", disk: "", how: "", fs: "btrfs", username: "", password: "", hostname: "vorbis", info: null, disks: null };
  }
  return params.flow;
}
const goStep = (flow, id) => router.replace(id, { flow });
const nextStep = (flow, from) => goStep(flow, ORDER[Math.min(ORDER.length - 1, ORDER.indexOf(from) + 1)]);
const prevStep = (flow, from) => goStep(flow, ORDER[Math.max(0, ORDER.indexOf(from) - 1)]);
const ask = (method, params) => call(method, params || {}).catch(() => null);
const gb = (bytes) => Math.round(bytes / GB);
const warnText = (code) => S["osiWarn_" + code] || code;
const reasonText = (code) => S["osiReason_" + code] || S.osiReasonOther;

async function loadInfo(flow) {
  if (!flow.info) flow.info = (await ask("osinstall.state")) || {};
  return flow.info;
}
async function loadDisks(flow, fresh) {
  if (!flow.disks || fresh) flow.disks = (await ask("osinstall.disks")) || { disks: [], boot: "" };
  return flow.disks;
}
const diskOf = (flow) => ((flow.disks && flow.disks.disks) || []).find((d) => d.path === flow.disk) || null;
async function askLeave() {
  const yes = await confirm({ title: S.osiLeaveTitle, text: S.osiLeaveText, ok: S.osiLeaveOk, cancel: S.osiLeaveKeep });
  if (yes) { try { await call("osinstall.reboot"); } catch (e) { /* nothing */ } }
}
const navButtons = (s, flow, from, { next = true, back = true, label = S.setupNext } = {}) => {
  const defs = [];
  if (back) defs.push({ id: "back", label: S.setupBack, press: () => prevStep(flow, from) });
  if (next) defs.push({ id: "next", label: label, main: true, press: () => nextStep(flow, from) });
  s.setButtons(defs);
};

// ---------------------------------------------------------------- 0 Controller
async function openSettingsPage(id, title) {
  let categories = [];
  try { categories = ((await call("settings.categories")) || {}).categories || []; } catch (e) { categories = []; }
  router.go("settings-page", { id, title, crumb: S.osiName, context: { categories, selected: "accessories" } });
}
function createController(params = {}) {
  const flow = flowOf(params);
  const icon0 = icon("gamepad", "osi-padicon");
  const cap = h("div.osi-padcap", { text: S.osiPadWaiting });
  const side = h("div.osi-padbox", icon0, cap);
  const s = stepScreen({ step: 0, title: S.osiControllerTitle, lead: S.osiControllerText, more: S.osiControllerMore, ...CRUMB, side,
    handlers: { onPress: (row) => press(row) } });
  s.setButtons([{ id: "skip", label: S.osiSkipPad, press: () => go(false) }]);
  const pads = () => (store.state.pads || []);
  let left = false;
  const rows = () => {
    const connected = pads();
    const bt = !!(flow.info && flow.info.bluetooth);
    return [
      { id: "pads", type: "info", label: S.osiPads, value: connected.length ? connected.map((p) => p.name || S.osiPadGeneric).join(", ") : S.osiPadsNone,
        icon: connected.length ? "check" : "gamepad" },
      bt ? { id: "bt", type: "info", label: "Bluetooth", value: S.osiBtReady, icon: "bluetooth", hint: S.osiBtHow }
        : { id: "bt", type: "info", label: "Bluetooth", value: S.osiBtNone, icon: "warn", hint: S.osiBtNoneHint },
      { id: "pair", type: "action", label: S.osiPair, icon: "bluetooth", enabled: bt, hint: bt ? "" : S.osiBtNone },
      { id: "usb", type: "info", label: S.osiUsb, value: S.osiUsbText, icon: "lan" },
    ];
  };
  function paint() {
    const connected = pads();
    cap.textContent = connected.length ? S.osiPadConnected : S.osiPadWaiting;
    side.classList.toggle("is-ok", connected.length > 0);
    s.list.setRows(rows());
  }
  // A controller (Bluetooth or USB) connects: say so and go on
  function arrived() {
    const connected = pads();
    if (left || !connected.length) return;
    left = true;
    toast({ title: S.osiPadConnected, body: connected.map((p) => p.name || S.osiPadGeneric).join(", "), icon: "gamepad", sound: false });
    go(true);
  }
  function go() { left = true; router.replace("osi-language", { flow }); }
  function press(row) {
    if (row.id === "pair") { openSettingsPage("accessories.pair", S.osiPair); return true; }
    return false;
  }
  const off = store.subscribe(["pads"], () => { if (inst.alive) { paint(); arrived(); } });
  const inst = screenOf(s, { destroy: off, onShow: paint });
  s.onCircle = null;
  s.list.setLoading();
  loadInfo(flow).then(() => { if (inst.alive) { paint(); arrived(); } });
  return inst;
}

// ---------------------------------------------------------------- 1 Language
function createLanguage(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 1, title: S.osiLanguageTitle, lead: S.osiLanguageText, more: S.osiLanguageMore, ...CRUMB, handlers: { onPress: (row) => pick(row) } });
  navButtons(s, flow, "osi-language", { back: false });
  s.setDisabled("next", !flow.language);
  s.list.setLoading();
  const rows = () => {
    const info = flow.info || {};
    const out = (info.languages || []).map((l) => ({ id: "lang:" + l.code, type: "action", label: l.name, icon: l.code === flow.language ? "check" : "globe",
      note: l.locale, lang: l }));
    out.push({ id: "boot", type: "info", label: S.osiBootMode, value: info.boot === "uefi" ? "UEFI" : "BIOS (legacy)", section: S.osiMachine });
    return out;
  };
  function pick(row) {
    if (!row.lang) return false;
    flow.language = row.lang.code;
    s.setDisabled("next", false);
    s.list.setRows(rows());
    return true;
  }
  const inst = screenOf(s);
  s.onCircle = () => askLeave();
  loadInfo(flow).then(() => { if (inst.alive) s.list.setRows(rows()); });
  return inst;
}

// ---------------------------------------------------------------- 2 Network
function createNetwork(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 2, title: S.osiNetworkTitle, lead: S.osiNetworkText, more: S.osiNetworkMore, ...CRUMB,
    handlers: { onPress: (row) => (row.id === "wifi" ? (openNetwork("network.wifi"), true) : row.id === "net" ? (openNetwork("network"), true) : false) } });
  navButtons(s, flow, "osi-network");
  const online = () => String((store.state.network && store.state.network.state) || "") === "connected" || !!(flow.info && flow.info.fake);
  const rows = () => {
    const n = store.state.network || {};
    return [
      { id: "state", type: "info", label: S.osiConnection, value: online() ? (n.name ? fmt(S.osiConnected, { name: n.name }) : S.osiConnectedPlain) : S.osiNotConnected,
        icon: online() ? "check" : "warn", hint: online() ? "" : S.osiNeedNetwork },
      { id: "wifi", type: "action", label: S.setupWifiPage, icon: "network" },
      { id: "net", type: "action", label: S.setupNetworkPage, icon: "lan" },
    ];
  };
  const paint = () => { s.list.setRows(rows()); s.setDisabled("next", !online()); };
  const off = store.subscribe(["network"], paint);
  const inst = screenOf(s, { destroy: off, onShow: paint });
  s.onCircle = () => prevStep(flow, "osi-network");
  loadInfo(flow).then(() => { if (inst.alive) paint(); });
  paint();
  return inst;
}

// ---------------------------------------------------------------- 3 Disk
function createDisk(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 3, title: S.osiDiskTitle, lead: S.osiDiskText, more: S.osiDiskMore, ...CRUMB, handlers: { onPress: (row) => pick(row) } });
  navButtons(s, flow, "osi-disk");
  s.setDisabled("next", !flow.disk);
  s.list.setLoading();
  const rows = () => ((flow.disks && flow.disks.disks) || []).map((d) => {
    const usable = !!d.usable;
    const tag = d.windows ? S.osiHasWindows : d.partitions.length ? S.osiHasData : S.osiEmpty;
    return { id: "disk:" + d.path, type: "action", label: d.model || d.path, icon: d.path === flow.disk ? "check" : d.removable ? "usb" : "storage",
      value: fmt(S.osiGb, { n: gb(d.size) }), note: d.path + (usable ? " · " + tag : ""), enabled: usable, hint: usable ? "" : reasonText(d.reason), disk: d };
  });
  function pick(row) {
    if (!row.disk || !row.disk.usable) return false;
    if (flow.disk !== row.disk.path) { flow.disk = row.disk.path; flow.how = ""; }
    s.setDisabled("next", false);
    s.list.setRows(rows());
    return true;
  }
  const inst = screenOf(s);
  s.onCircle = () => prevStep(flow, "osi-disk");
  loadDisks(flow, true).then(() => {
    if (!inst.alive) return;
    if (!rows().length) s.list.setRows([{ id: "none", type: "info", label: S.osiNoDisks, value: "", enabled: false }]);
    else s.list.setRows(rows());
  });
  return inst;
}

// ---------------------------------------------------------------- 4 Type of installation
function createType(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 4, title: S.osiTypeTitle, lead: S.osiTypeText, more: S.osiTypeMore, ...CRUMB, handlers: { onPress: (row) => pick(row) } });
  navButtons(s, flow, "osi-type");
  const disk = () => diskOf(flow);
  const optionOk = (how) => !!(disk() && disk().options && disk().options[how] && disk().options[how].ok);
  if (!flow.how) flow.how = optionOk("whole") ? "whole" : optionOk("free") ? "free" : "";
  const rows = () => {
    const d = disk();
    const win = !!(d && d.windows);
    const free = d ? (d.free || []).reduce((m, g) => Math.max(m, g.size), 0) : 0;
    const out = [
      { id: "how:whole", type: "action", label: S.osiWhole, icon: flow.how === "whole" ? "check" : "storage", section: S.osiHow,
        enabled: optionOk("whole"), hint: optionOk("whole") ? (win ? S.osiWholeWindows : S.osiWholeNote) : S.osiReasonOther },
      { id: "how:free", type: "action", label: S.osiFree, icon: flow.how === "free" ? "check" : "storage",
        enabled: optionOk("free"), hint: optionOk("free") ? fmt(S.osiFreeNote, { n: gb(free) }) : S.osiFreeNone },
      { id: "fs:btrfs", type: "action", label: "btrfs", icon: flow.fs === "btrfs" ? "check" : "folder", section: S.osiFs, hint: S.osiBtrfsNote },
      { id: "fs:ext4", type: "action", label: "ext4", icon: flow.fs === "ext4" ? "check" : "folder", hint: S.osiExt4Note },
    ];
    return out;
  };
  const paint = () => { s.list.setRows(rows()); s.setDisabled("next", !flow.how); };
  function pick(row) {
    if (row.id.startsWith("how:")) { if (!row.enabled) return false; flow.how = row.id.slice(4); }
    else if (row.id.startsWith("fs:")) flow.fs = row.id.slice(3);
    else return false;
    paint();
    return true;
  }
  const inst = screenOf(s);
  s.onCircle = () => prevStep(flow, "osi-type");
  paint();
  return inst;
}

// ---------------------------------------------------------------- 5 Account
function createAccount(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 5, title: S.osiAccountTitle, lead: S.osiAccountText, more: S.osiAccountMore, ...CRUMB, handlers: { onPress: (row) => edit(row) } });
  navButtons(s, flow, "osi-account");
  let errors = ["username", "password"];
  const rows = () => [
    { id: "username", type: "action", label: S.osiUserName, icon: "user", value: flow.username, hint: errors.includes("username") && flow.username ? S.osiUserBad : S.osiUserHint },
    { id: "password", type: "action", label: S.osiPassword, icon: "lock", value: flow.password ? "•".repeat(Math.min(12, flow.password.length)) : "",
      hint: errors.includes("password") && flow.password ? S.osiPasswordShort : S.osiPasswordHint },
    { id: "hostname", type: "action", label: S.osiHostname, icon: "screen", value: flow.hostname, hint: errors.includes("hostname") ? S.osiHostBad : S.osiHostHint },
  ];
  async function validate() {
    const r = await ask("osinstall.check", { username: flow.username, password: flow.password, hostname: flow.hostname });
    errors = (r && r.errors) || ["username"];
    s.setDisabled("next", errors.length > 0);
    s.list.setRows(rows());
  }
  async function edit(row) {
    const title = row.id === "username" ? S.osiUserName : row.id === "password" ? S.osiPassword : S.osiHostname;
    const v = await askText({ title, initial: row.id === "password" ? "" : flow[row.id], secret: row.id === "password", learn: false });
    if (v === null) return true;
    flow[row.id] = row.id === "password" ? v : v.trim();
    validate();
    return true;
  }
  const inst = screenOf(s);
  s.onCircle = () => prevStep(flow, "osi-account");
  validate();
  return inst;
}

// ---------------------------------------------------------------- 6 Summary
function createSummary(params = {}) {
  const flow = flowOf(params);
  const s = stepScreen({ step: 6, title: S.osiSummaryTitle, lead: S.osiSummaryText, more: S.osiSummaryMore, ...CRUMB });
  s.setButtons([
    { id: "back", label: S.setupBack, press: () => prevStep(flow, "osi-summary") },
    { id: "go", label: S.osiInstall, main: true, press: () => start() },
  ]);
  let plan = null;
  const d = diskOf(flow);
  const lang = ((flow.info && flow.info.languages) || []).find((l) => l.code === flow.language);
  const gpus = (flow.info && flow.info.gpus) || [];
  const rows = () => {
    const out = [
      { id: "s-lang", type: "info", label: S.osiLanguageTitle, value: lang ? lang.name : "" },
      { id: "s-disk", type: "info", label: S.osiDiskTitle, value: d ? (d.model || d.path) + " · " + fmt(S.osiGb, { n: gb(d.size) }) : "" },
      { id: "s-how", type: "info", label: S.osiHow, value: flow.how === "whole" ? S.osiWhole : S.osiFree },
      { id: "s-fs", type: "info", label: S.osiFs, value: flow.fs + (flow.fs === "btrfs" ? " · " + S.osiSnapshots : "") },
      { id: "s-user", type: "info", label: S.osiUserName, value: flow.username + " @ " + flow.hostname },
      { id: "s-boot", type: "info", label: S.osiBoot, value: ((flow.info || {}).boot === "uefi" ? "UEFI" : "BIOS") + " · GRUB" },
      { id: "s-carry", type: "info", label: S.osiCarry, value: S.osiCarryValue },
      { id: "s-gpu", type: "info", label: S.osiGpu, value: gpus.length ? gpus.map((g) => S["osiGpu_" + g] || g).join(" + ") : S.osiGpuNone },
    ];
    for (const w of (plan && plan.warnings) || []) out.push({ id: "w-" + w, type: "info", label: warnText(w), value: "", icon: "warn", section: S.osiAttention });
    return out;
  };
  const inst = screenOf(s);
  s.onCircle = () => prevStep(flow, "osi-summary");
  s.list.setLoading();
  ask("osinstall.plan", { disk: flow.disk, how: flow.how, fs: flow.fs }).then((p) => {
    plan = p || { ok: false, warnings: [], errors: ["disk_missing"] };
    if (!inst.alive) return;
    s.list.setRows(rows());
    s.setDisabled("go", !plan.ok);
  });
  async function start() {
    if (!plan || !plan.ok) return;
    if (flow.how === "whole") {
      const yes = await confirm({ title: S.osiEraseTitle, text: fmt(S.osiEraseText, { disk: (d && (d.model || d.path)) || flow.disk, n: d ? gb(d.size) : 0 }),
        ok: S.osiEraseOk, cancel: S.osiEraseCancel });
      if (!yes || !isTop(inst)) return;
    }
    const r = await ask("osinstall.start", { choices: { language: flow.language, disk: flow.disk, how: flow.how, fs: flow.fs, username: flow.username,
      password: flow.password, hostname: flow.hostname, confirmed: true } });
    if (!r || r.ok === false) {
      dialog({ title: S.osiFailedTitle, text: (r && r.message) || S.errorGeneric, buttons: [{ id: "ok", label: S.ok }] });
      return;
    }
    router.replace("osi-progress", { flow });
  }
  return inst;
}

// ---------------------------------------------------------------- Progress
function createProgress(params = {}) {
  const flow = flowOf(params);
  let items = [];
  let finished = false;
  const s = stepScreen({ step: 0, title: S.osiProgressTitle, lead: S.osiProgressText, more: S.osiProgressMore, ...CRUMB });
  s.setButtons([{ id: "cancel", label: S.setupCancel, press: () => cancel() }]);
  const bar = h("div.progress.setup-overall", h("i"));
  s.el.querySelector(".flow-sub").after(bar);
  const stepRow = (i) => ({ id: "it:" + i.id, type: "info", label: S["osiStep_" + i.id] || i.id,
    value: i.state === "done" ? S.osiStepDone : i.state === "running" ? i.percent + " %" : "", icon: i.state === "done" ? "check" : i.state === "running" ? "download" : "clock" });
  function paint(p) {
    if (Array.isArray(p.items)) items = p.items;
    bar.style.setProperty("--p", (Number(p.percent) || 0) / 100);
    s.setLead(fmt(S.osiProgressSub, { n: Math.round(Number(p.percent) || 0) }));
    s.list.setRows(items.map(stepRow));
  }
  async function cancel() {
    if (finished) return;
    const yes = await confirm({ title: S.osiCancelTitle, text: S.osiCancelText, ok: S.osiCancelOk, cancel: S.osiCancelKeep });
    if (yes && !finished) ask("osinstall.cancel");
  }
  const offs = [
    on("osinstall.progress", (p) => { if (!finished) paint(p || {}); }),
    on("osinstall.done", (p) => {
      finished = true;
      router.replace("osi-done", { flow, ok: !!(p && p.ok), error: (p && p.error) || "" });
    }),
  ];
  s.list.setLoading();
  const inst = screenOf(s, { destroy: () => offs.forEach((off) => off()) });
  s.onCircle = () => cancel();
  return inst;
}

// ---------------------------------------------------------------- Done
function createDone(params = {}) {
  const flow = flowOf(params);
  const ok = !!params.ok;
  const cancelled = params.error === "cancelled";
  const s = stepScreen({ step: 0, title: ok ? S.osiDoneTitle : cancelled ? S.osiCancelledTitle : S.osiFailedTitle,
    lead: ok ? S.osiDoneText : cancelled ? S.osiCancelledText : (params.error || S.errorGeneric), ...CRUMB });
  s.setButtons(ok
    ? [{ id: "restart", label: S.osiRestart, main: true, press: async () => {
      const r = await ask("osinstall.reboot");
      if (r && r.message) toast({ title: S.osiName, body: r.message, icon: "info", sound: false });
    } }]
    : [{ id: "again", label: S.osiAgain, main: true, press: () => router.replace("osi-summary", { flow }) }]);
  s.list.setRows(ok ? [{ id: "ok", type: "info", label: S.osiRemoveMedium, value: "", icon: "storage" }]
    : [{ id: "err", type: "info", label: S.osiNothingChanged, value: "", icon: "warn" }]);
  return screenOf(s);
}

export const screens = [
  { id: "osi-controller", create: createController },
  { id: "osi-language", create: createLanguage },
  { id: "osi-network", create: createNetwork },
  { id: "osi-disk", create: createDisk },
  { id: "osi-type", create: createType },
  { id: "osi-account", create: createAccount },
  { id: "osi-summary", create: createSummary },
  { id: "osi-progress", create: createProgress },
  { id: "osi-done", create: createDone },
];
