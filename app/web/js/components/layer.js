// Layer above the screen: dimming + panel + its own focus scope.
// Basis for menu, selection list and dialog (transitions per 07 section 7).
import { h, after, enter } from "../core/dom.js";
import { nav } from "../core/nav.js";

const open = new Set();

// If the screen underneath changes (e.g. through an event from Python), all layers close;
// except a fixed one (sticky), which only its owner closes (notice "shutting down")
document.addEventListener("couch-screen-change", () => { for (const api of [...open].reverse()) if (!api.sticky) api.close("external"); });

export function layerHost() {
  return document.getElementById("layers") || document.body;
}

// opts: panel (Element), cls, initial, onPad(button, ev) -> bool, onBack(), onClose(reason), sticky
// reason is "external" if the screen underneath has changed
export function openLayer(opts) {
  const dim = h("div.layer-dim");
  const el = h("div.layer", { class: opts.cls || "" }, dim, opts.panel);
  opts.panel.classList.add("layer-panel");
  layerHost().append(el);
  enter(el);
  let closed = false;
  const api = {
    el,
    scope: null,
    sticky: !!opts.sticky,
    close(reason) {
      if (closed) return;
      closed = true;
      open.delete(api);
      nav.popScope(api.scope);
      if (opts.onClose) opts.onClose(reason);
      el.classList.add("is-leave");
      el.inert = true;
      after("--t-menu-out", () => el.remove());
    },
    get closed() { return closed; },
  };
  open.add(api);
  api.scope = nav.pushScope(el, {
    name: opts.name || "layer",
    initial: opts.initial,
    onPad: opts.onPad,
    onBack: () => (opts.onBack ? opts.onBack() : api.close()),
  });
  return api;
}
