// Small views and notices of the overlay that the core triggers:
//   confirm        confirmation {id, title, text, buttons: [{value, label}], default, timeout}
//                  -> overlay.confirmResult {id, value}; Circle, PS and timeout deliver default
//   disconnected   "Controller disconnected" (last pad gone, game in front)
//   quit-progress  progress ring while PS + Options are held
//   hint card      event hint {id: "mouse-mode", seconds}: mouse mode mapping, without focus;
//                  {id: "cards-mode", layout, spots?, seconds}: pointer mode mapping;
//                  {id: "opti-mode", seconds}: mapping in the OptiScaler menu (E118)
//   saver          screen saver after idle (idle.py): black, a quiet clock that moves to a different
//                  place every minute (against burn-in); any button and PS close it
import { h, icon, after, enter } from "../core/dom.js";
import { notify } from "../core/bridge.js";
import { store } from "../core/store.js";
import { S } from "../core/strings.js";
import { dialog } from "../components/dialog.js";
import { clockLabel } from "../components/statusbar.js";

// ---------------------------------------------------------------- Bildschirmschoner
export function createSaver(params, api) {
  const clock = h("div.saver-clock");
  const el = h("div.saver", clock);
  const place = () => {
    clock.textContent = clockLabel(new Date(), store.ui.clock24h !== false);
    const w = Math.max(0, innerWidth - clock.offsetWidth);
    const hgt = Math.max(0, innerHeight - clock.offsetHeight);
    clock.style.left = Math.round(Math.random() * w) + "px";
    clock.style.top = Math.round(Math.random() * hgt) + "px";
  };
  let timer = null;
  // If the view closes before the first frame (key in the same frame, core closes), the clock
  // must not keep running on a detached node and reschedule itself every minute (E99)
  let closed = false;
  const tick = () => {
    if (closed) return;
    place();
    timer = setTimeout(tick, (60 - new Date().getSeconds()) * 1000 + 50);
  };
  const frame = requestAnimationFrame(tick);
  return {
    el, quiet: true,
    onPad() { api.close(); return true; },
    onPs() { api.close(); },
    destroy() { closed = true; cancelAnimationFrame(frame); clearTimeout(timer); },
  };
}

// ---------------------------------------------------------------- Confirmation
// Without buttons the old form {ok?, cancel?} with true/false applies.
export function createConfirm(params, api) {
  const el = h("div.ov-confirm");
  const given = Array.isArray(params.buttons) && params.buttons.length ? params.buttons : null;
  const buttons = given
    ? given.map((b, i) => ({ id: "b" + i, label: b.label || String(b.value), value: b.value }))
    : [{ id: "b0", label: params.cancel || S.cancel, value: false }, { id: "b1", label: params.ok || S.ok, value: true }];
  const fallback = given ? (params.default === undefined ? null : params.default) : !!params.default;
  // Focus is on the default (the harmless choice), otherwise on the first button
  const initial = (buttons.find((b) => b.value === fallback) || buttons[0]).id;
  let answered = false;
  const answer = (value) => {
    if (answered || !api.isActive()) return;
    answered = true;
    notify("overlay.confirmResult", { id: params.id, value });
    api.close();
  };
  return {
    el, quiet: true,
    // The PS button does not silently answer a confirmation with yes: it counts as the default
    onPs(p) { if (p.kind === "short" || p.kind === "long") answer(fallback); },
    // open only once the view area exists: the dialog puts its own area on top
    onOpen() {
      dialog({
        title: params.title || "", text: params.text || "",
        timeout: Number(params.timeout) > 0 ? Number(params.timeout) : 0, timeoutResult: initial, initial,
        buttons: buttons.map((b) => ({ id: b.id, label: b.label })),
      }).then((result) => {
        const hit = buttons.find((b) => b.id === result);
        answer(hit ? hit.value : fallback);
      });
    },
  };
}

// ---------------------------------------------------------------- Controller disconnected
// Nothing to operate, so no focus either. Any pad key proves that one is back.
export function createDisconnected(params, api) {
  // After waking up (params.resume): the connection that the PS button woke us with breaks off when
  // the USB devices restart; the core closes the notice as soon as the controller is back
  const title = params.resume ? S.padWakeTitle : params.connected ? S.padBackTitle : S.padLostTitle;
  const text = params.text || (params.resume ? S.padWakeText : params.connected ? S.padBackText : S.padLostText);
  const el = h("div.ov-center",
    h("div.notice", { "data-bounds": true }, icon("gamepad"),
      // Plugged in again: the heading says so too (before, it kept saying "disconnected")
      h("div.notice-title", { text: title }),
      h("div.notice-text", { text })));
  return { el, onPad() { api.close(); return true; }, onPs() { api.close(); } };
}

// ---------------------------------------------------------------- Game is closing
// Progress 0…1 arrives with the event "ps" {kind: "options", progress}
export function createQuitProgress(params) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "ringp");
  svg.setAttribute("viewBox", "0 0 100 100");
  const mk = (cls) => { const c = document.createElementNS(NS, "circle"); c.setAttribute("class", cls); for (const [k, v] of Object.entries({ cx: 50, cy: 50, r: 44, pathLength: 100 })) c.setAttribute(k, v); return c; };
  const arc = mk("ringp-arc");
  svg.append(mk("ringp-rest"), arc);
  const set = (p) => arc.style.setProperty("stroke-dashoffset", String(100 - Math.max(0, Math.min(1, Number(p) || 0)) * 100));
  set(params.progress);
  const el = h("div.ov-center",
    h("div.notice", { "data-bounds": true }, svg,
      h("div.notice-title", { text: S.quitTitle }),
      h("div.notice-text.clamp2", { text: params.title || S.quitText }),
      h("div.notice-hint", { text: S.quitText })));
  return {
    el, set,
    onPs(p) {
      if (p.kind === "options") set(p.cancelled ? 0 : p.progress);
      // Released before the ring was full: Python reports the abort and closes the
      // view itself (overlay.close); here only reset the ring
      if (p.kind === "options-cancel") set(0);
    },
    onPad() { return true; },
  };
}

// ---------------------------------------------------------------- Hint card
// Mouse mode mapping as app/couch/input/padmouse.py defines it (the source; Triangle
// and the PS button are handled by the shell). The "Mouse mode" panel in the Control Center shows it too.
export const MOUSE_KEYS = [
  ["mouseStickL", "mouseStickLDo"],
  ["mouseStickR", "mouseStickRDo"],
  ["mouseClick", "mouseClickDo"],
  ["mouseL2", "mouseL2Do"],
  ["mouseR3", "mouseR3Do"],
  ["mouseL3", "mouseL3Do"],
  ["mouseDpad", "mouseDpadDo"],
  ["mouseTriangle", "mouseTriangleDo"],
  ["mouseCircle", "mouseCircleDo"],
  ["mouseSquare", "mouseSquareDo"],
  ["mouseL1R1", "mouseL1R1Do"],
  ["mousePs", "mousePsDo"],
];

// Pointer mode (profile "cards", E97) for games that are played only with the mouse; the jump spots
// per game are in padmouse.LAYOUTS (event hint {id: "cards-mode", layout, spots?})
export const CARDS_KEYS = [
  ["mouseStickL", "mouseStickLDo"],
  ["cardsClick", "cardsClickDo"],
  ["cardsCancel", "cardsCancelDo"],
  ["mouseStickR", "mouseStickRDo"],
  ["mouseL3", "mouseL3Do"],
  ["cardsOptions", "cardsOptionsDo"],
  ["mouseTriangle", "mouseTriangleDo"],
  ["mousePs", "mousePsDo"],
];
// OptiScaler menu (profile "opti", E118): Cross is the space bar there, Options is Insert (padmouse.KEYS_OPTI)
export const OPTI_KEYS = [
  ["mouseDpad", "optiDpadDo"],
  ["optiCross", "optiCrossDo"],
  ["mouseCircle", "optiCircleDo"],
  ["mouseL1R1", "optiL1R1Do"],
  ["mouseStickL", "mouseStickLDo"],
  ["optiR2", "optiR2Do"],
  ["mouseStickR", "mouseStickRDo"],
  ["cardsOptions", "optiOptionsDo"],
];
export const CARDS_SPOTS = {
  hearthstone: [
    ["cardsR1", "hsEndTurn"], ["cardsL1", "hsBoard"], ["cardsUp", "hsEnemyHero"],
    ["cardsDown", "hsHand"], ["cardsLeft", "hsOwnHero"], ["cardsRight", "hsHeroPower"],
  ],
};
// Own jump spots (E99, event hint … spots: names as in the option pad_spots): they replace the
// built-in spot of the same key. They are saved with "hold Create + key"; the text says so.
const SPOT_KEYS = [["r1", "cardsR1"], ["l1", "cardsL1"], ["up", "cardsUp"], ["down", "cardsDown"],
  ["left", "cardsLeft"], ["right", "cardsRight"]];

function cardsSpots(p) {
  const own = new Set(Array.isArray(p.spots) ? p.spots : []);
  const base = new Map(CARDS_SPOTS[p.layout] || []);
  return SPOT_KEYS.filter(([name, key]) => own.has(name) || base.has(key))
    .map(([name, key]) => [key, own.has(name) ? "cardsSpotOwnDo" : base.get(key)]);
}

const HINTS = {
  "mouse-mode": () => ({
    icon: "mouse", title: S.hintMouseTitle, text: S.hintMouseText,
    items: MOUSE_KEYS.map(([key, does]) => [S[key], S[does]]),
  }),
  "opti-mode": () => ({
    icon: "gamepad", title: S.hintOptiTitle, text: S.hintOptiText,
    items: OPTI_KEYS.map(([key, does]) => [S[key], S[does]]),
  }),
  "cards-mode": (p) => {
    const spots = cardsSpots(p);
    return {
      icon: "gamepad", title: S.hintCardsTitle,
      text: (spots.length ? S.hintCardsTextSpots : S.hintCardsText) + " " + S.hintCardsSpotSet,
      items: [...spots, ...CARDS_KEYS].map(([key, does]) => [S[key], S[does]]),
    };
  },
};

let hintEl = null;
let hintTimer = null;

function dropHint(animate) {
  clearTimeout(hintTimer);
  hintTimer = null;
  const old = hintEl;
  hintEl = null;
  if (!old) return;
  if (!animate) { old.remove(); return; }
  old.classList.add("is-leave");
  after("--t-toast-out", () => old.remove());
}

// p: {id, seconds}; host: element of the overlay. The page ignores unknown hints.
export function showHint(p, host) {
  const make = p && HINTS[p.id];
  if (!make || !host) return false;
  dropHint(false);
  const def = make(p);
  const half = Math.ceil(def.items.length / 2);
  const column = (items) => h("div.hintcard-col", items.map(([key, does]) => h("div.hintcard-row",
    h("span.hintcard-key", { text: key }), h("span.hintcard-do", { text: does }))));
  hintEl = h("div.hintcard", { "data-bounds": true, dataset: { hint: p.id } },
    h("div.hintcard-head", icon(def.icon),
      h("div.hintcard-titles", h("div.hintcard-title", { text: def.title }), h("div.hintcard-text", { text: def.text }))),
    h("div.hintcard-body", column(def.items.slice(0, half)), column(def.items.slice(half))));
  host.append(hintEl);
  enter(hintEl);
  const seconds = Number(p.seconds) > 0 ? Math.min(60, Number(p.seconds)) : 8;
  hintTimer = setTimeout(() => dropHint(true), seconds * 1000);
  return true;
}

export function hideHint() { dropHint(true); }

// ---------------------------------------------------------------- Small web window (pages and purchases of the game)
// The small window itself (WebKit) comes from the core, above this layer; here only the darkened background and the button legend. The pad belongs
// to the core while it is open (shell.web_open): arrows move the focus, Cross activates, L/R scroll, Circle closes.
export function createWeb(params, api) {
  const hint = (name, text) => h("span.ov-web-hint", icon(name), h("span", { text }));
  // The focus ring of vorbis around the small window (the window itself is native, from the core, and lies on top; the ring is outside)
  const w = Number(params.w) || 0, hgt = Number(params.h) || 0;
  const frame = h("div.ov-web-frame", { style: w && hgt ? { width: w + "px", height: hgt + "px" } : {} });
  const el = h("div.ov-web", frame,
    h("div.ov-web-hints", h("span.ov-web-hint", { text: S.webMove }), h("span.ov-web-hint", { text: S.webScroll }),
      hint("btn-cross", S.webOpen), hint("btn-circle", S.webClose)));
  return { el, quiet: true };
}
