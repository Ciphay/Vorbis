// Full-screen notice while the console is shutting down, restarting, switching to the desktop or
// handing over to Steam. Before, the Home stayed normally operable until the apps were closed and the machine
// went off: pressing the seemingly right thing got no answer. The panel blocks input
// (no focus, every key is swallowed) and names the apps that are being closed right now.
// Both roles use it (power menu in the Home and in the Control Center). Only whoever
// opened it closes it: when power.do fails, is rejected or returns in check mode.
import { h, icon } from "../core/dom.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { openLayer } from "./layer.js";

const TITLES = { off: S.endOff, reboot: S.endReboot, "restart-session": S.endRestart, desktop: S.endDesktop, steam: S.endSteam };
const ICONS = { off: "power", reboot: "restart", "restart-session": "restart-screen", desktop: "desktop", steam: "steam" };

let shown = 0;

// Is the panel showing? (The Home then no longer jumps back to the app that was just in front)
export function endingShown() {
  return shown > 0;
}

// Actions the panel exists for (suspend ends nothing and returns)
export function hasEnding(action) {
  return Object.prototype.hasOwnProperty.call(TITLES, action);
}

// note: second line (for Steam the way back to the console)
export function openEnding(action, { note = "" } = {}) {
  const apps = h("div.ending-apps");
  const panel = h("div.ending", { "data-bounds": true },
    icon(ICONS[action] || "power"),
    h("div.ending-title", { text: TITLES[action] || S.endOff }),
    note ? h("div.ending-note", { text: note }) : null,
    apps);
  const paint = () => {
    const titles = (store.state.running || []).filter((r) => r && r.title).map((r) => fmt(S.quoted, { text: r.title }));
    apps.textContent = titles.length ? fmt(S.endClosing, { titles: titles.join(", ") }) : "";
    apps.hidden = !titles.length;
  };
  paint();
  shown += 1;
  const unsub = store.subscribe(["running"], paint);
  const layer = openLayer({
    panel, cls: "is-ending", name: "ending", sticky: true,
    onPad: () => true,
    onBack: () => {},
    onClose: () => { shown -= 1; unsub(); },
  });
  return { close: () => layer.close(), get closed() { return layer.closed; } };
}
