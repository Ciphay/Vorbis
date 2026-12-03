import { nav } from "./nav.js";
import { notify, isMock } from "./bridge.js";

function sendPad(button) {
  if (isMock) window.__couch.dispatch("pad", { button, repeat: false });
  else notify("input.inject", { button });
}

const MOUSE_REST_MS = 5000;

export function enablePointer() {
  const focusable = (e) => {
    const el = e.target && e.target.closest ? e.target.closest("[data-focus]") : null;
    return el && nav.isFocusable(el) ? el : null;
  };
  const root = document.documentElement;
  let restTimer = null;
  const showCursor = () => {
    root.classList.add("has-mouse");
    clearTimeout(restTimer);
    restTimer = setTimeout(() => root.classList.remove("has-mouse"), MOUSE_REST_MS);
  };
  document.addEventListener("mousemove", (e) => {
    if (e.movementX || e.movementY) showCursor();
    const el = focusable(e);
    if (el && el !== nav.current) nav.focus(el, { pointer: true });
  }, true);
  document.addEventListener("click", (e) => {
    const el = focusable(e);
    if (!el) return;
    if (el !== nav.current) nav.focus(el, { pointer: true });
    sendPad("cross");
  }, true);
  let wheelAt = 0;
  document.addEventListener("wheel", (e) => {
    e.preventDefault();
    const now = performance.now();
    if (now - wheelAt < 60) return;
    wheelAt = now;
    const horizontal = Math.abs(e.deltaX) > Math.abs(e.deltaY);
    const dir = horizontal ? (e.deltaX > 0 ? "right" : "left") : (e.deltaY > 0 ? "down" : "up");
    sendPad(dir);
  }, { passive: false, capture: true });
  document.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    sendPad("circle");
  }, true);
}
