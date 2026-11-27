// General list made of rows (row format from docs/RPC.md). Settings, game settings
// and the Control Center panels draw with it; the page does not know any individual setting.
//
// Row: {id, type, label, value, options:[{value,label,note?}], min, max, step, unit, enabled,
//       hint, note, page, confirm:{title,text,ok,cancel}, trial, secret}
// type: toggle | select | slider | text | action | confirm-action | info | page
//   hint   explanation; unfolds while the row has focus
//   note   short state: on the right when the row otherwise shows nothing there (switch, subpage,
//          hidden text), otherwise as a sub-line
//   enabled false = locked (dimmed). It stays focusable only if it carries an explanation
//          (hint): that way one can read why; cross does nothing.
// Extensions (all optional, for panels and game settings):
//   section  section title; if set on a row, it appears once above the first row
//   indent   indented sub-item
//   icon     symbol name on the left;  art: EntryView for a preview image on the left
//   type "progress": progress 0…100 with valueText (downloads)
//
// handlers:
//   onSet(row, value) -> Promise<result>       toggle, select, slider, text
//   onAction(row) -> Promise<result>           action; confirm-action after a confirmed prompt
//   onResult(row, result)                      evaluates the result (rows, message, error, page, trial, ui);
//                                              if missing, the list only takes rows and reports error
//   onPage(row)                                row of type page
//   onText(row) -> Promise<string|null>        on-screen keyboard; null = cancelled
//   onError(text, row)                         call failed (exception)
//   onPress(row, node) -> true                 own handling of cross
//   onHeld(node)                               after redrawing, this element carries the
//                                              held focus (a menu or dialog lies above it)
//   emptyText                                  text of the single row of an empty list
//   alwaysFocus                                if the list consists only of locked rows, the first one carries the focus
import { h, icon, cssPx, cssMs, settledRect, DECIMAL, skelDelay } from "../core/dom.js";
import { S } from "../core/strings.js";
import { sound } from "../core/sound.js";
import { openPicker, sameValue } from "./picker.js";
import { confirm } from "./dialog.js";
import { artBox } from "./art.js";
import { nav } from "../core/nav.js";


const PAGE_ROWS = 5;             // rows per L2/R2
const LOAD_HINT_MS = 300;        // for this long the placeholder of a loading list stays empty
// Slider: a held direction accelerates (factor on the step size after this many repeats)
const HOLD_STEPS = [[14, 5], [6, 2]];

function str(value) {
  if (value === null || value === undefined || value === false) return "";
  if (value === true) return S.on;
  return String(value);
}

function optionLabel(row) {
  const opt = (row.options || []).find((o) => o && sameValue(o.value, row.value));
  if (opt) return str(opt.label === undefined ? opt.value : opt.label);
  return str(row.value);
}

function sliderParts(row) {
  const min = Number(row.min ?? 0);
  const max = Number(row.max ?? 100);
  const span = max - min || 1;
  const raw = Number(row.value ?? min);
  const value = Math.max(min, Math.min(max, Number.isFinite(raw) ? raw : min));
  const step = Number(row.step) > 0 ? Number(row.step) : 1;
  return { min, max, step, p: (value - min) / span, value };
}

function sliderText(row, value) {
  const text = String(Math.round(value * 100) / 100).replace(".", DECIMAL);      // decimal separator of the language (dom.js)
  const unit = String(row.unit || "").trim();
  return unit ? text + " " + unit : text;
}

// Text that the row shows on the right as its value (switch, slider and progress draw themselves)
function valueText(row) {
  switch (row.type) {
    case "toggle": case "slider": case "progress": return "";
    case "select": return optionLabel(row);
    // hidden input: the core never delivers the value; if one is there anyway, show only dots
    case "text": return row.secret ? (row.value ? S.secretSet : "") : str(row.value);
    default: return str(row.value);
  }
}

// note is on the right when there would otherwise be no text there
function noteRight(row) {
  return row.note && row.type !== "slider" && row.type !== "progress" && !valueText(row) ? String(row.note) : "";
}
function noteBelow(row) {
  return row.note && !noteRight(row) ? String(row.note) : "";
}

function focusable(row) {
  return row.enabled !== false || !!row.hint;
}

// What determines the structure of a row; if only the value changes, its element stays
function signature(row) {
  const art = row.art ? [row.art.id, row.art.art && (row.art.art.tile || row.art.art.cover)] : null;
  return JSON.stringify([row.type || "info", row.enabled !== false, row.label, row.hint, row.icon, art, !!row.indent, !!row.secret]);
}

export function createRowList(handlers = {}) {
  const track = h("div.rows-track");
  // data-scroll: the right stick scrolls the list row by row (core/nav.js, E99)
  const el = h("div.rows", { "data-scroll": true }, track);
  const scrollbar = h("div.scrollbar", { hidden: true });
  let rows = [];
  let scroll = 0;
  let loading = false;
  const byEl = new WeakMap();
  const sending = new Map();      // row -> {busy, next, has, confirmed}: changes in order, the latest wins
  const acting = new Set();       // actions whose answer is still pending
  let hold = { id: null, count: 0 };

  const rowById = (id) => rows.find((r) => r.id === id) || null;
  const nodeById = (id) => [...track.querySelectorAll(".row")].find((n) => n.dataset.rowId === String(id)) || null;
  const focusNodes = () => [...track.querySelectorAll(".row[data-focus]")];

  // ---------------------------------------------------------------- Drawing
  function side(row) {
    const text = valueText(row);
    const note = noteRight(row);
    const shown = text || note;
    const value = (cls) => (shown ? h("span.row-value" + (cls || ""), { text: shown }) : null);
    switch (row.type) {
      case "toggle":
        return h("div.row-side", value(), h("span.toggle" + (row.value ? ".is-on" : ""), h("span.toggle-knob")));
      case "slider": {
        const s = sliderParts(row);
        return h("div.row-side", h("div.slider", { style: { "--p": s.p } },
          h("span.slider-val", { text: sliderText(row, s.value) }),
          h("div.slider-line", h("div.slider-fill"), h("div.slider-knob"))));
      }
      case "progress": {
        const p = Math.max(0, Math.min(100, Number(row.value) || 0));
        return h("div.row-side", h("span.row-value", { text: row.valueText || "" }),
          h("div.progress" + (row.busy ? ".is-busy" : ""), { style: { "--p": p / 100 } }, h("i")));
      }
      case "page":
        return h("div.row-side", value(), icon("chevron", "row-chevron"));
      case "text":
        return h("div.row-side", h("span.row-value" + (shown ? "" : ".is-none"), { text: shown || S.textEmpty }));
      default:
        return shown ? h("div.row-side", value()) : null;
    }
  }

  function build(row) {
    const off = row.enabled === false;
    const node = h("div.row.is-" + (row.type || "info") + (off ? ".is-off" : "") + (row.indent ? ".is-sub" : ""),
      { "data-focus": focusable(row), dataset: { rowId: row.id === undefined || row.id === null ? "" : String(row.id), sig: signature(row) } },
      row.art ? h("div.row-art", artBox(row.art, { withTitle: false })) : null,
      row.icon ? icon(row.icon, "row-icon") : null,
      h("div.row-main",
        h("div.row-label", { text: row.label || "" }),
        row.hint ? h("div.row-hint", { text: row.hint }) : null));
    byEl.set(node, row);
    refresh(node, row);
    return node;
  }

  // Redraws value and state of a row (the element and its focus stay)
  function refresh(node, row) {
    const main = node.querySelector(".row-main");
    const below = noteBelow(row);
    let noteEl = main.querySelector(".row-note");
    if (below) {
      if (!noteEl) { noteEl = h("div.row-note"); main.querySelector(".row-label").after(noteEl); }
      if (noteEl.textContent !== below) noteEl.textContent = below;
    } else if (noteEl) {
      noteEl.remove();
    }
    const old = node.querySelector(".row-side");
    const next = side(row);
    // Switch: keep the element and only toggle .is-on, so the transition (color and knob) runs instead of recreating it already on
    const oldToggle = old && old.querySelector(".toggle"), newToggle = next && next.querySelector(".toggle");
    if (oldToggle && newToggle) {
      oldToggle.classList.toggle("is-on", newToggle.classList.contains("is-on"));
      const ov = old.querySelector(".row-value"), nv = next.querySelector(".row-value");
      if (ov && nv) ov.textContent = nv.textContent; else if (ov || nv) old.replaceWith(next);
    }
    else if (old && next) old.replaceWith(next); else if (old) old.remove(); else if (next) node.append(next);
    node.classList.toggle("is-busy", acting.has(row.id));
    if (node.classList.contains("is-focus")) showFull(node);
  }

  // A value clipped on the right (path, long sentence) is shown in full under the row when focused
  function showFull(node) {
    const main = node.querySelector(".row-main");
    const old = main.querySelector(".row-full");
    const value = node.querySelector(".row-side > .row-value");
    const clipped = value && value.scrollWidth > value.clientWidth + 1;
    // If the value is shown fully below, the shortened one on the right steps back (otherwise it would appear twice)
    node.classList.toggle("has-full", !!clipped);
    if (!clipped) { if (old) old.remove(); return; }
    if (old) { old.textContent = value.textContent; old.classList.add("is-open"); return; }
    // Created collapsed and opened on the next frame, so it expands by transition and can collapse the same way on blur
    const full = h("div.row-full", { text: value.textContent });
    const hint = main.querySelector(".row-hint");
    if (hint) hint.before(full); else main.append(full);
    void full.offsetHeight;
    full.classList.add("is-open");
  }

  function emptyRow() {
    const text = loading ? (loadingText || S.setLoading) : (handlers.emptyText || S.empty);
    // Even an empty list has a row: this keeps the rule "exactly one focus". While loading there is
    // a placeholder bar (and below it two rows without focus) instead of a sentence
    if (loading) {
      return h("div.row.is-info.is-empty.is-loading", { "data-focus": true, "aria-label": text },
        h("div.row-main", h("span.skel-bar", { style: "--skel-w:46%;--skel-delay:" + skelDelay() })));
    }
    return h("div.row.is-info.is-empty", { "data-focus": true },
      h("div.row-main", h("div.row-label", { text })));
  }

  function render() {
    // The same entry (otherwise the same position) keeps the focus when the list is refreshed. If
    // a menu or dialog lies above, this applies to the element that holds the focus.
    const focused = nav.current && track.contains(nav.current) ? nav.current : null;
    const held = focused ? null : track.querySelector(".row.is-held");
    const keep = focused || held;
    const keepId = keep ? keep.dataset.rowId : null;
    const keepIndex = keep ? focusNodes().indexOf(keep) : -1;

    const old = new Map();
    for (const node of track.querySelectorAll(".row")) {
      const id = node.dataset.rowId;
      if (id && !old.has(id) && !node.classList.contains("is-empty")) old.set(id, node);
    }
    const wanted = [];
    // When the rows arrive after the placeholder: they fade in gently (css/base.css .is-reveal)
    const revealing = rows.length > 0 && !!track.querySelector(".is-loading, .is-skel");
    let section = null;
    for (const row of rows) {
      if (row.type === "section") { wanted.push(h("div.row-section", { text: row.label || "" })); section = row.label; continue; }
      if (row.section && row.section !== section) { section = row.section; wanted.push(h("div.row-section", { text: section })); }
      const id = row.id === undefined || row.id === null ? "" : String(row.id);
      let node = id ? old.get(id) : null;
      if (node && node.dataset.sig === signature(row)) {
        old.delete(id);
        byEl.set(node, row);
        node.toggleAttribute("data-focus", focusable(row));
        refresh(node, row);
      } else {
        node = build(row);
      }
      wanted.push(node);
    }
    if (!rows.length) {
      wanted.push(emptyRow());
      if (loading) {
        wanted.push(...[64, 52].map((w, i) => h("div.row.is-info.is-skel", { "aria-hidden": "true" },
          h("div.row-main", h("span.skel-bar", { style: "--skel-w:" + w + "%;--skel-delay:" + skelDelay((i + 1) * 120) })))));
      }
    }
    // A page of only locked rows: the first one still carries the focus (exactly one focus,
    // circle leads back)
    if (handlers.alwaysFocus && rows.length && !wanted.some((n) => n.hasAttribute("data-focus"))) {
      const first = wanted.find((n) => n.classList.contains("row"));
      if (first) first.setAttribute("data-focus", "");
    }
    if (revealing) {
      wanted.slice(0, 14).forEach((node, i) => {
        node.style.setProperty("--rv-delay", i * 40 + "ms");
        node.classList.add("is-reveal");
        node.addEventListener("animationend", () => node.classList.remove("is-reveal"), { once: true });
      });
    }
    // Touch only what changes: an element that stays keeps ring and transitions
    const keepSet = new Set(wanted);
    for (const child of [...track.children]) if (!keepSet.has(child)) child.remove();
    let at = track.firstChild;
    for (const node of wanted) {
      if (node === at) { at = at.nextSibling; continue; }
      track.insertBefore(node, at);
    }
    if (keep && !keep.isConnected) {
      const nodes = focusNodes();
      const again = nodes.find((n) => n.dataset.rowId === keepId) || nodes[Math.max(0, Math.min(keepIndex, nodes.length - 1))];
      if (again && focused) nav.focus(again);
      else if (again && held) { again.classList.add("is-held"); if (handlers.onHeld) handlers.onHeld(again); }
    }
    updateScroll();
  }

  function updateScroll(target, settling) {
    // The description expansion changes the row height during the transition: readjust the scroll at its end
    if (!settling) { clearTimeout(updateScroll.timer); updateScroll.timer = setTimeout(() => updateScroll(target, true), 400); }
    const tr = settledRect(track);
    const view = settledRect(el).height;
    const content = tr.height;
    const max = Math.max(0, content - view);
    const node = target || track.querySelector(".is-focus") || track.querySelector(".is-held");
    // Scrolled edges fade out via --rows-fade (CSS is-cut-top/-bottom); the focused row
    // keeps enough distance that it never stands in this gradient itself
    const pad = cssPx("--rows-fade");
    if (node && view > 0) {
      const all = track.querySelectorAll("[data-focus]");
      const nr = settledRect(node);
      const top = nr.top - tr.top;
      const bottom = top + nr.height;
      if (node === all[0]) scroll = 0;                               // also show the section title above
      else if (node === all[all.length - 1]) scroll = max;            // also show the locked rows below
      else if (top - pad < scroll) scroll = top - pad;
      else if (bottom + pad > scroll + view) scroll = bottom + pad - view;
    }
    scroll = Math.max(0, Math.min(max, scroll));
    track.style.setProperty("--scroll", scroll + "px");
    // A half-scrolled row would otherwise peek out under the heading
    el.classList.toggle("is-cut-top", scroll > 0.5);
    el.classList.toggle("is-cut-bottom", scroll < max - 0.5);
    if (max > 0 && view > 0) {
      scrollbar.hidden = false;
      scrollbar.style.height = Math.max(view * 0.1, view * view / content) + "px";
      scrollbar.style.setProperty("--sb-y", (scroll / content) * view + "px");
    } else {
      scrollbar.hidden = true;
    }
  }

  // ---------------------------------------------------------------- Changing
  function fail(e, row) {
    const text = (e && e.message) || S.settingsFailed;
    if (handlers.onError) handlers.onError(text, row);
    else console.error("rows: " + text);
  }

  function deliver(row, result) {
    if (handlers.onResult) { handlers.onResult(row, result); return; }
    if (!result || typeof result !== "object") return;
    if (Array.isArray(result.rows)) setRows(result.rows);
    if (result.error) fail({ message: result.message }, row);
  }

  function show(id, value) {
    const row = rowById(id);
    const node = nodeById(id);
    if (!row) return;
    row.value = value;
    if (node) refresh(node, row);
  }

  // Value the row currently shows from here while its change is in flight
  function localValue(st) {
    return st.has ? st.next : st.shown;
  }

  // Show the value immediately, then send it to the core. Only one call runs per row at a time; if
  // a new value arrives meanwhile (held slider, switch twice), only the latest goes out afterwards.
  function commit(row, value) {
    const id = row.id;
    let st = sending.get(id);
    if (!st) { st = { busy: false, has: false, next: undefined, shown: value, confirmed: row.value }; sending.set(id, st); }
    st.next = value;
    st.shown = value;
    st.has = true;
    show(id, value);
    if (!st.busy) pump(id, st);
  }

  async function pump(id, st) {
    st.busy = true;
    while (st.has) {
      const value = st.next;
      st.has = false;
      const row = rowById(id) || { id };
      let result;
      try {
        result = handlers.onSet ? await handlers.onSet(row, value) : undefined;
      } catch (e) {
        if (!st.has) { sending.delete(id); show(id, st.confirmed); }
        fail(e, row);
        continue;
      }
      const failed = !!(result && typeof result === "object" && result.error);
      if (!failed) st.confirmed = value;
      if (st.has) continue;                 // a newer value is waiting: skip this intermediate result
      sending.delete(id);
      if (failed) show(id, st.confirmed);
      deliver(rowById(id) || row, result);
    }
    st.busy = false;
    if (sending.get(id) === st) sending.delete(id);
  }

  async function runAction(row) {
    if (!handlers.onAction || acting.has(row.id)) return;
    acting.add(row.id);
    const mark = () => { const n = nodeById(row.id); if (n) n.classList.toggle("is-busy", acting.has(row.id)); };
    mark();
    try {
      const result = await handlers.onAction(row);
      acting.delete(row.id);
      mark();
      deliver(rowById(row.id) || row, result);
    } catch (e) {
      acting.delete(row.id);
      mark();
      fail(e, row);
    }
  }

  async function activate(node, ev) {
    const row = byEl.get(node);
    if (!row) { ev.detail.sound = null; return; }
    if (handlers.onPress && handlers.onPress(row, node) === true) return;
    if (row.enabled === false) { ev.detail.sound = "edge"; return; }
    try {
      switch (row.type) {
        case "toggle":
          ev.detail.sound = row.value ? "toggle-off" : "toggle-on";
          commit(row, !row.value);
          break;
        case "select": {
          const value = await openPicker({ options: row.options || [], value: row.value, anchor: node });
          const now = rowById(row.id) || row;
          if (value !== undefined && !sameValue(value, now.value)) commit(now, value);
          break;
        }
        case "text": {
          if (!handlers.onText) { ev.detail.sound = null; break; }
          const text = await handlers.onText(row);
          const now = rowById(row.id) || row;
          // hidden input: the old value is unknown, even an empty input counts (= remove)
          if (typeof text === "string" && (now.secret || text !== str(now.value))) commit(now, text);
          break;
        }
        case "page":
          if (handlers.onPage) handlers.onPage(row);
          break;
        case "confirm-action": {
          const c = row.confirm || {};
          const yes = await confirm({ title: c.title || row.label, text: c.text || row.hint || "", ok: c.ok || row.label, cancel: c.cancel });
          if (yes) await runAction(rowById(row.id) || row);
          break;
        }
        case "action":
          await runAction(row);
          break;
        default:
          ev.detail.sound = null;      // info rows and sliders do nothing on cross
      }
    } catch (e) {
      fail(e, row);
    }
  }

  track.addEventListener("press", (e) => {
    const node = e.target.closest(".row");
    if (node) activate(node, e);
  });
  track.addEventListener("nav-focus", (e) => {
    const node = e.target.closest(".row");
    if (!node) return;
    showFull(node);
    updateScroll(node);
  });
  track.addEventListener("nav-blur", (e) => {
    const node = e.target.closest(".row");
    const full = node && node.querySelector(".row-full");
    if (full) {                                   // collapses smoothly, then goes away (unless the row is focused again)
      full.classList.remove("is-open");
      setTimeout(() => { if (full.isConnected && !full.classList.contains("is-open")) full.remove(); }, cssMs("--t-expand") + 80);
    }
    if (node) node.classList.remove("has-full");
  });
  // Slider: left/right change the value in steps, it takes effect immediately. Held, it goes faster.
  track.addEventListener("nav-move", (e) => {
    const node = e.target.closest(".row");
    const row = node && byEl.get(node);
    const dir = e.detail.dir;
    if (!row || row.type !== "slider" || (dir !== "left" && dir !== "right")) return;
    e.preventDefault();
    if (row.enabled === false) { sound.play("edge"); return; }
    const key = row.id + dir;
    hold = e.detail.repeat && hold.id === key ? { id: key, count: hold.count + 1 } : { id: key, count: 0 };
    const factor = (HOLD_STEPS.find(([after]) => hold.count >= after) || [0, 1])[1];
    const s = sliderParts(row);
    const moved = s.value + (dir === "right" ? 1 : -1) * s.step * factor;
    // stay on the step-size grid, hit the ends
    const snapped = s.min + Math.round((moved - s.min) / s.step) * s.step;
    const next = Math.round(Math.max(s.min, Math.min(s.max, snapped)) * 1e6) / 1e6;
    if (next === s.value) { sound.play("edge"); return; }
    sound.play("focus", { repeat: !!e.detail.repeat });
    commit(row, next);
  });

  function setRows(next) {
    loading = false;
    clearTimeout(waitTimer);
    el.classList.remove("is-waiting");
    rows = (next || []).filter((r) => r && typeof r === "object").map((r) => ({ ...r }));
    // A row whose change is still in flight keeps showing the value from here: otherwise the slider
    // jumps back if an older state of the page arrives in between
    for (const [id, st] of sending) {
      const row = rowById(id);
      if (row) row.value = localValue(st);
    }
    render();
  }

  // Placeholder while the page is loading. Its text ("Loading …" or text) appears
  // only after delayMs: fast pages (almost all) do not flash up that way.
  let waitTimer = null;
  let loadingText = null;
  function setLoading(delayMs = LOAD_HINT_MS, text = null) {
    loading = true;
    loadingText = text;
    rows = [];
    render();
    clearTimeout(waitTimer);
    el.classList.toggle("is-waiting", delayMs > 0);
    if (delayMs > 0) waitTimer = setTimeout(() => el.classList.remove("is-waiting"), delayMs);
  }

  // L2/R2: page by one page (07 section 8)
  function page(delta) {
    const nodes = focusNodes();
    const at = nodes.indexOf(nav.current);
    if (at < 0) return false;
    const next = nodes[Math.max(0, Math.min(nodes.length - 1, at + delta * PAGE_ROWS))];
    if (!next || next === nav.current) { sound.play("edge"); return true; }
    nav.focus(next);
    sound.play("focus");
    return true;
  }

  return {
    el, scrollbar, setRows, setLoading, page,
    get rows() { return rows; },
    get loading() { return loading; },
    rowOf: (node) => byEl.get(node),
    nodeOf: nodeById,
    first: () => focusNodes()[0] || null,
    update: () => updateScroll(),
  // Scroll the row with this id into the visible area (without focus; e.g. the marked area)
    show: (id) => { const node = nodeById(id); if (node) updateScroll(node); },
  // Scroll position in pixels (a second list should stand the same way, e.g. the areas of a subpage)
    get scrollTop() { return scroll; },
    setScroll(px) { scroll = Math.max(0, Number(px) || 0); updateScroll(); },
  };
}
