// The overlay's screen host: system screens (settings and what it opens) over the running game, without the Home coming to the front.
// Same screen modules and the same router as the Home page (each page has its own copy of the router); Circle on the first screen closes
// the view. A screen this page does not have goes to the Home (ui.open with handover).
import { h } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { router } from "../core/router.js";
import { registerSystemScreens } from "../screens/system.js";

let registered = null;          // Promise: the screens are loaded once

function ensureScreens() {
  if (!registered) registered = registerSystemScreens(router, (text) => console.error(text));
  return registered;
}

export function createScreens(params, api) {
  const el = h("div.ov-screens");
  let alive = true;
  router.init(el, {
    onRoot: () => api.close(),
    fallback: (id, p) => { call("ui.open", { screen: id, params: p || {}, handover: true }).catch((e) => console.error("ui.open " + id + ": " + (e && e.message || e))); },
  });
  ensureScreens().then(() => {
    if (!alive) return;
    router.go(String(params.screen || "settings"), params.params || {});
  });
  return {
    el,
    quiet: false,
    destroy() { alive = false; router.reset(); },
  };
}
