// Notification at the top right (07 section 6.4): slides in from the right, stays for its time, slides
// out. The display time comes with the notification (toast.seconds = setting "display duration").
//
// If several arrive in quick succession they stack (at most three), each for its own
// time counted from its arrival. A queue would be wrong: the core only keeps the overlay visible for as
// long as the most recent notification is showing (shell.on_toast); a waiting one would never be seen.
import { h, icon, after, enter, cssMs } from "../core/dom.js";
import { sound } from "../core/sound.js";
import { artBox } from "./art.js";
import { role, call, isMock } from "../core/bridge.js";

const MAX_VISIBLE = 3;
let host = null;
const showing = [];              // {el, timer, id}

function hostEl() {
  if (!host || !host.isConnected) {
    host = h("div.toasts");
    document.body.append(host);
  }
  return host;
}

// Unknown icon names (the core may invent new ones) fall back to the bell
function iconName(name) {
  return name && document.getElementById(name) ? name : "bell";
}

function leave(item) {
  const at = showing.indexOf(item);
  if (at < 0) return;
  showing.splice(at, 1);
  clearTimeout(item.timer);
  item.el.classList.add("is-leave");
  after("--t-toast-out", () => item.el.remove());
}

function stayMs(item) {
  const seconds = Number(item.seconds);
  if (Number.isFinite(seconds) && seconds > 0) return Math.min(60, seconds) * 1000;
  return item.stay || cssMs("--t-toast-stay");
}

// item: {id?, title?, body, icon?, image?, entry?, sound?, seconds? (seconds), stay? (ms)}
export function toast(item) {
  if (typeof item === "string") item = { body: item };
  if (!item || (!item.body && !item.title)) return;
  // Only the toast window draws notifications (one stack): a page that makes its own hands it to the core, which sends it there
  if (role !== "toast" && !isMock) {
    const { title, body, icon: ic, id } = item;
    // the sound is this page's (the toast window is not "in front" for the sound rules), so the toast window gets none
    if (item.sound !== false) sound.play(typeof item.sound === "string" && item.sound ? item.sound : "toast");
    call("ui.toast", { title, body, icon: ic, sound: false, id }).catch(() => {});
    return;
  }
  // The same notification again (the event goes to both sides, a component may pass it
  // along): do not show it twice
  if (item.id !== undefined && item.id !== null && item.id !== "" && showing.some((s) => s.id === String(item.id))) return;
  while (showing.length >= MAX_VISIBLE) leave(showing[0]);
  const iconBox = h("div.toast-icon");
  if (item.entry) iconBox.append(artBox(item.entry, { withTitle: false }));
  else if (item.image) iconBox.append(h("img", { src: item.image, alt: "" }));
  else iconBox.append(icon(iconName(item.icon)));
  const el = h("div.toast", { "data-bounds": true, dataset: { toastId: item.id === undefined || item.id === null ? "" : String(item.id) } },
    iconBox,
    h("div.toast-body",
      item.title ? h("div.toast-title", { text: item.title }) : null,
      h("div.toast-text", { text: item.body || "" })));
  hostEl().append(el);
  enter(el);
  const mine = { el, timer: null, id: el.dataset.toastId || null };
  showing.push(mine);
  if (item.sound !== false) sound.play(typeof item.sound === "string" && item.sound ? item.sound : "toast");
  mine.timer = setTimeout(() => leave(mine), stayMs(item));
  // TEMP trace (notification stacking): which page, how many on screen, where this one sits
  requestAnimationFrame(() => console.info("TOASTDBG page=" + (document.body.dataset.role || "?") + " add '" + (item.title || item.body) + "' count=" + showing.length +
    " tops=" + [...hostEl().children].map((e) => Math.round(e.getBoundingClientRect().top)).join(",")));
}

