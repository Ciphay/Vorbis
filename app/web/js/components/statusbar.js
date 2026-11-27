// Status bar at the top right: gear (Home only), network, controller battery, clock.
// The clock ticks once a minute; otherwise nothing is redrawn here.
//   Clock         24 hours or 12 hours with AM/PM (state.ui.clock24h, Einstellungen › Home-Bildschirm)
//   Network       cable or Wi-Fi; "limited" (connected, no internet) dimmed with warning color, otherwise struck through
//   Gear          blue dot as soon as a system update is available (state.update_available)
//   Moon          sleep-mode timer is running (state.sleep_timer, E107): moon and remaining time "42 Min.", display only
import { h, icon, setIcon } from "../core/dom.js";
import { params } from "../core/bridge.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";

const SVG_NS = "http://www.w3.org/2000/svg";

// Battery as a small image of its own: frame, pole and a fill according to level
export function batteryIcon(level, charging) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "ic battery" + (charging ? " is-charging" : "") + (level !== null && level <= 15 && !charging ? " is-low" : ""));
  svg.setAttribute("viewBox", "0 0 24 24");
  const frame = document.createElementNS(SVG_NS, "rect");
  for (const [k, v] of Object.entries({ x: 2.5, y: 7.5, width: 17, height: 9, rx: 1.8, fill: "none", stroke: "currentColor", "stroke-width": 2 })) frame.setAttribute(k, v);
  const pole = document.createElementNS(SVG_NS, "path");
  pole.setAttribute("d", "M22 10.5v3");
  for (const [k, v] of Object.entries({ fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round" })) pole.setAttribute(k, v);
  const fill = document.createElementNS(SVG_NS, "rect");
  const pct = level === null || level === undefined ? 0 : Math.max(0, Math.min(100, level));
  for (const [k, v] of Object.entries({ x: 5, y: 10, width: Math.round(12 * pct) / 100, height: 4, rx: 0.6, fill: "currentColor" })) fill.setAttribute(k, v);
  svg.append(frame, pole, fill);
  return svg;
}

// network.state per docs/RPC.md: connected | limited | offline | unknown
export function networkUp(network) {
  return !!network && (network.state === "connected" || network.state === "limited");
}

export function networkIcon(network) {
  if (!networkUp(network)) return "network-off";
  return network.type === "wifi" ? "network" : "lan";
}

// "20:15" or "8:15 PM"
export function clockLabel(date, h24) {
  const minutes = String(date.getMinutes()).padStart(2, "0");
  if (h24) return String(date.getHours()).padStart(2, "0") + ":" + minutes;
  const hours = date.getHours();
  return (hours % 12 || 12) + ":" + minutes + " " + (hours < 12 ? S.clockAm : S.clockPm);
}

// Fixed time for test photos (?clock=20:15); still follows the time format
function fixedDate(text) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(text || "");
  if (!m) return null;
  const d = new Date(2026, 0, 1, Number(m[1]), Number(m[2]), 0, 0);
  return Number.isNaN(d.getTime()) ? null : d;
}

// State of the network as short text: name of the Wi-Fi or “Wired (LAN)”, otherwise what is missing
export function networkLabel(network) {
  const n = network || {};
  if (n.state === "limited") return S.netLimited;
  if (n.state === "offline") return S.netOffline;
  if (n.state !== "connected") return "";
  if (n.type === "wifi") return n.name ? String(n.name) : S.netWifi;
  return n.type === "ethernet" ? S.netEthernet : (n.name ? String(n.name) : S.netConnected);
}

// What is loading right now: installs, downloads of the store and the browser. null if nothing is running,
// otherwise {percent} of the first one with a known state (null: state not yet known)
const JOB_ACTIVE = new Set(["queued", "running", "finishing", "installing"]);    // installing: without a share (E114)
export function activeTransfer(state) {
  const items = [];
  for (const j of state.store_jobs || []) items.push(Number(j.percent) || null);
  for (const j of state.jobs || []) if (JOB_ACTIVE.has(j.state)) items.push(j.state === "running" ? Number(j.percent) || 0 : null);
  for (const d of state.downloads || []) {
    if (d.state === "running" || d.state === "queued") items.push(d.state === "running" && d.total > 0 ? Number(d.percent) || 0 : null);
  }
  if (!items.length) return null;
  const known = items.find((p) => p !== null);
  return { percent: known === undefined ? null : Math.round(known) };
}

// E107: remaining time of the sleep-mode timer in whole minutes, rounded up and at least 1 (like the note
// "Noch 42 Min." in the power menu, power.timer_note); until in Unix seconds. null: no timer
export function timerMinutesLeft(timer, now = Date.now()) {
  const until = timer && Number(timer.until);
  if (!until) return null;
  return Math.max(1, Math.ceil((until * 1000 - now) / 60000));
}

// withGear: show the gear (Home); onSettings: called on Cross on the gear;
// netText: next to the network icon its state is shown as text (Control Center)
// One arrangement for all screens (07 11.4): right-aligned up to x=1832, from the right come clock,
// network, controller battery, then (only on the Home page) download, power and gear. The network icon
// thus sits at the same place everywhere; a text for the network (Control Center) sits to the left of the icons.
// extra: elements between gear and network (power on the Home page)
// downloads: icon with state while something is loading (wish 2026-10-21; display only, the list is
// in the Control Center under "Downloads")
export function createStatusbar({ withGear = false, onSettings, netText = false, extra = null, downloads = false } = {}) {
  const clock = h("span.status-clock");
  const net = icon("lan");
  const netLabel = netText ? h("span.status-net.ell") : null;
  const mini = h("div.status-mini", netLabel, net);
  let pad = null;
  const gear = withGear ? h("div.status-gear#status-gear", { "data-focus": true }, icon("gear"), h("span.status-dot")) : null;
  if (gear && onSettings) gear.addEventListener("press", onSettings);
  const dlPct = h("span.status-dl-pct");
  const dl = downloads ? h("div.status-dl", { hidden: true }, icon("download"), dlPct) : null;
  // E107: sleep-mode timer left of the download icon (or of the network where there is none); looks like the
  // download icon (home.css .status-timer, values from tokens.css block E107-timer)
  const moonLeft = h("span.status-timer-left");
  const moon = h("div.status-timer", { hidden: true }, icon("moon"), moonLeft);
  const el = h("div.status" + (netText ? ".has-net-text" : ""), gear, extra, moon, dl, mini, clock);
  const fixed = fixedDate(params.get("clock"));
  let moonTimer = null;

  // Redraw as soon as the remaining time drops by a minute (own alarm, the clock ticks at the full minute)
  function paintTimer(state) {
    clearTimeout(moonTimer);
    moonTimer = null;
    const left = timerMinutesLeft(state.sleep_timer);
    moon.hidden = left === null;
    if (left === null) return;
    moonLeft.textContent = fmt(S.timerLeft, { n: left });
    const rest = Number(state.sleep_timer.until) * 1000 - Date.now();
    if (rest > 60000) moonTimer = setTimeout(() => paintTimer(store.state), (rest % 60000 || 60000) + 20);
  }

  function tick() {
    clock.textContent = clockLabel(fixed || new Date(), store.ui.clock24h !== false);
  }
  function schedule() {
    const now = new Date();
    timer = setTimeout(() => { tick(); schedule(); }, (60 - now.getSeconds()) * 1000 - now.getMilliseconds() + 20);
  }
  function update(state) {
    setIcon(net, networkIcon(state.network));
    net.classList.toggle("is-off", !networkUp(state.network));
    net.classList.toggle("is-warn", !!state.network && state.network.state === "limited");
    if (netLabel) {
      netLabel.textContent = networkLabel(state.network);
      netLabel.classList.toggle("is-warn", !!state.network && state.network.state === "limited");
    }
    const first = (state.pads || [])[0];
    const next = first && first.battery !== null && first.battery !== undefined ? batteryIcon(first.battery, first.charging) : null;
    if (pad) pad.remove();
    pad = next;
    // Battery left of the network: the network icon stays next to the clock, whether a controller is there or not
    if (pad) net.before(pad);
    if (gear) gear.classList.toggle("has-dot", !!state.update_available);
    if (dl) {
      const t = activeTransfer(state);
      dl.hidden = !t;
      dlPct.hidden = !t || t.percent === null;
      dlPct.textContent = t && t.percent !== null ? fmt(S.jobRunning, { n: t.percent }) : "";
    }
    paintTimer(state);
    tick();
  }

  let timer = null;
  schedule();
  update(store.state);
  const unsub = store.subscribe(["network", "pads", "ui", "update_available", "sleep_timer"].concat(downloads ? ["jobs", "store_jobs", "downloads"] : []), update);
  return { el, gear, destroy() { clearTimeout(timer); clearTimeout(moonTimer); unsub(); } };
}
