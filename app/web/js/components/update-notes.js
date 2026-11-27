// "What's new" in Vorbis OS (E133): changelog to page through and the one-time notice after an update.
//   showUpdateNotes(notes)  notes = {title, version, sections: [{label, value, note}], empty} from settings.action
//                           (“What's new”, result {notes}) or update.notes (docs/RPC.md). The core picks the
//                           language; Up/Down and the right stick scroll (scrollTextDialog, dialog.js).
//   watchWhatsNew()         sys.state.whatsnew {version, since}: When the home screen is on top and visible, it asks once
//                           "Vorbis OS X is installed" (Later | What's new). Every answer sends update.seen,
//                           a change of the screen underneath does not (then once more later).
import { h } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { router } from "../core/router.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { CLOSED, dialog, messageDialog, scrollTextDialog } from "./dialog.js";
import { layerHost } from "./layer.js";
import { introActive } from "./intro.js";

const RETRY_MS = 2000;          // how often to check whether the home screen is free (only while a notice is pending)

export function showUpdateNotes(notes) {
  const n = notes && typeof notes === "object" ? notes : {};
  const sections = (Array.isArray(n.sections) ? n.sections : []).filter((s) => s && typeof s.value === "string" && s.value);
  const body = h("div.un-body", sections.length
    ? sections.map((s) => h("div.un-part",
      h("div.un-head", { text: String(s.label || "") }),
      s.note ? h("div.un-note", { text: String(s.note) }) : null,
      h("div.un-text", { text: s.value })))
    : h("div.un-text", { text: n.empty || S.unEmpty }));
  // data-bounds: a panel that scrolls vertically (scrolled-away sections intentionally lie outside)
  return scrollTextDialog({ title: n.title || S.unTitle, box: h("div.un-box", { "data-bounds": true }, body), body });
}

// Fetch the changelog from the core and show it (notice on the home screen); if that fails, a short sentence instead of nothing
async function fetchAndShow(params) {
  let notes;
  try {
    notes = await call("update.notes", params);
  } catch (e) {
    await messageDialog({ title: S.unTitle, text: (e && e.message) || S.errorGeneric });
    return;
  }
  await showUpdateNotes(notes);
}

let timer = null;
let asking = false;
const answered = new Set();      // already answered in this page (the core clears whatsnew only afterwards)

function pending() {
  const w = store.state.whatsnew;
  return w && typeof w === "object" && w.version && !answered.has(String(w.version)) ? w : null;
}

// Free means: home on top, visible, no start animation, no panel above it, the overlay not operable
function homeFree() {
  return !!router.top && router.top.id === "home" && store.visible && !introActive()
    && store.state.overlay !== "active" && !layerHost().querySelector(".layer:not(.is-leave)");
}

async function ask() {
  const w = pending();
  if (!w || asking) return;
  if (!homeFree()) { schedule(); return; }
  asking = true;
  const version = String(w.version);
  try {
    const choice = await dialog({
      title: fmt(S.unInstalledTitle, { version }), text: S.unInstalledText,
      buttons: [{ id: "later", label: S.unLater }, { id: "show", label: S.unShow }], initial: "show",
    });
    if (choice === CLOSED) { schedule(); return; }        // screen underneath changed: once more later
    answered.add(version);
    call("update.seen", { version }).catch(() => {});
    if (choice === "show") await fetchAndShow({ which: "new", since: w.since || "" });
  } finally {
    asking = false;
  }
}

function schedule() {
  clearTimeout(timer);
  if (pending()) timer = setTimeout(ask, RETRY_MS);
}

let watching = false;
export function watchWhatsNew() {
  if (watching) return;
  watching = true;
  store.subscribe(["whatsnew"], schedule);
  schedule();
}
