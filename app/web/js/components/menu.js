// Menu (07 section 6.7): panel with entries on the 72 grid. For the options of an entry
// and the on/off menu.
import { h, icon, skelDelay } from "../core/dom.js";
import { nav } from "../core/nav.js";
import { openLayer } from "./layer.js";

// items: [{id, label, icon?, enabled?, note?}] or {sep: true}
// opts: cls (panel position via CSS), style (position in pixels), layerCls, initial (id), title (header line),
//       late: Promise<items[] | null> - the menu opens at once with a placeholder row (pulsing bar) and gets its entries when
//       the promise resolves (null or a rejection closes it without a choice)
// Result: id of the chosen entry or null
export function openMenu(items, opts = {}) {
  return new Promise((resolve) => {
    let result = null;
    // data-scroll: the right stick steps through the entries like the d-pad (core/nav.js, E99)
    const panel = h("div.menu" + (opts.cls ? "." + opts.cls : ""), { "data-bounds": true, "data-scroll": true, style: opts.style || null });
    if (opts.title) panel.append(h("div.menu-title.ell", { text: opts.title }));
    const addItems = (list) => {
      for (const item of list) {
        if (!item) continue;
        if (item.sep) { panel.append(h("div.menu-sep")); continue; }
        const off = item.enabled === false;
        const el = h("div.menu-item" + (off ? ".is-off" : ""), { "data-focus": !off, dataset: { id: item.id } },
          item.icon ? icon(item.icon) : null,
          h("span", { text: item.label }),
          item.note ? h("small", { text: item.note }) : null);
        el.addEventListener("press", () => { result = item.id; layer.close(); });
        panel.append(el);
      }
    };
    addItems(items);
    // Entries still on their way: two placeholder rows (the first one focusable, so the layer has a focus)
    const waiting = opts.late ? [0, 1].map((i) => h("div.menu-item.is-skel", { "data-focus": i === 0 },
      h("span.skel-bar", { style: "--skel-w:" + (i ? 40 : 62) + "%;--skel-delay:" + skelDelay(i * 120) }))) : [];
    for (const w of waiting) panel.append(w);
    const layer = openLayer({
      panel, name: "menu", cls: opts.layerCls || "",
      // Compared by id instead of being put into a selector: paths (start file) may contain " and \,
      // querySelector then threw, and the menu would not open at all
      initial: opts.initial ? [...panel.querySelectorAll(".menu-item")].find((n) => n.dataset.id === String(opts.initial)) || null : null,
      onPad: (b, ev) => {
        // Options closes the menu again (07 section 8)
        if (b === "options" && !ev.repeat) { layer.close(); return true; }
        return opts.onPad ? opts.onPad(b, ev) === true : false;
      },
      onClose: () => resolve(result),
    });
    // Long lists (e.g. the genres in the store) are taller than the panel: the chosen entry stays in view
    // (request 2026-10-19: "In the dropdown list the entries do not scroll down along")
    const follow = (el, smooth) => {
      if (!el || panel.scrollHeight <= panel.clientHeight) return;
      const pad = el.offsetHeight;
      let top = panel.scrollTop;
      if (el.offsetTop - pad < top) top = el.offsetTop - pad;
      else if (el.offsetTop + el.offsetHeight + pad > top + panel.clientHeight) top = el.offsetTop + el.offsetHeight + pad - panel.clientHeight;
      top = Math.max(0, Math.min(top, panel.scrollHeight - panel.clientHeight));
      if (top !== panel.scrollTop) panel.scrollTo({ top, behavior: smooth ? "smooth" : "auto" });
    };
    panel.addEventListener("nav-focus", (e) => follow(e.target.closest(".menu-item"), true));
    requestAnimationFrame(() => follow(panel.querySelector(".menu-item.is-focus"), false));
    if (opts.onOpen) opts.onOpen(layer);
    if (opts.late) {
      Promise.resolve(opts.late).then((list) => list, () => null).then((list) => {
        if (!Array.isArray(list)) { layer.close(); return; }
        for (const w of waiting) w.remove();
        addItems(list);
        const first = panel.querySelector(".menu-item[data-focus]");
        if (first) nav.focus(first);
      });
    }
  });
}
