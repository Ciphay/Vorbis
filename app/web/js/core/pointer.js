// Mouse for the Home, the overlay and the system installer (on the very first start no controller is paired yet). The pointer only drives
// what the controller drives: moving over a focusable element focuses it, a click presses it, the wheel moves the focus (up and down,
// sideways with the horizontal wheel), the right button goes back.
// Keyboard: main.js binds the arrow keys, Enter, Escape and the rest to pad buttons (bindKeyboard); the right button goes to Python as
// the circle button like them.
import { nav } from "./nav.js";
import { notify, isMock } from "./bridge.js";

// A pad key: through Python in the console (routed and handled like the pad), straight into the page in the browser (mock)
function sendPad(button) {
  if (isMock) window.__couch.dispatch("pad", { button, repeat: false });
  else notify("input.inject", { button });
}

const MOUSE_REST_MS = 5000;          // the cursor hides this long after the mouse stops

export function enablePointer() {
  const focusable = (e) => {
    const el = e.target && e.target.closest ? e.target.closest("[data-focus]") : null;
    return el && nav.isFocusable(el) ? el : null;
  };
  // The console UI hides the cursor (cursor: none); while the mouse is really used it is shown, and it hides again when the mouse rests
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
    if (now - wheelAt < 60) return;                     // a notch of the wheel is one step, not a burst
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
