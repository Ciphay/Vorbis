// On-screen keyboard (07 section 6.3): German layout (QWERTZ with umlauts and ß), layer
// for digits and symbols, shift once or locked.
//   purpose "field": text is produced here (field with caret), “Done” delivers osk.done {text}
//   purpose "app":   every character goes immediately via osk.type / osk.key to the foreground app
//   secret           password: the field shows dots, "Kennwort anzeigen" (eye, R3) reveals it
//   learn: false     suggestions yes, but remember nothing (text editor, E99: files also contain passwords)
// Pad: Cross = key, Square = delete, Triangle = space, L2 = shift (twice = locked),
// L3 = symbol layer, L1/R1 = caret, R2 or Options = Done, Circle = close without accepting,
// R3 = accept the first word suggestion (password: show password). Suggestions: bar above the keys
// (core/predict.js), never for passwords; learning happens only from Vorbis OS's own fields.
import { h, icon, setIcon } from "../core/dom.js";
import { notify } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { LANGUAGE, S } from "../core/strings.js";
import { openMenu } from "../components/menu.js";
import { learn, loadWords, suggest } from "../core/predict.js";

const LETTERS_DE = [
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "ß"],
  ["q", "w", "e", "r", "t", "z", "u", "i", "o", "p", "ü"],
  ["a", "s", "d", "f", "g", "h", "j", "k", "l", "ö", "ä"],
  ["y", "x", "c", "v", "b", "n", "m", ",", "."],
];
// English (2026-10-25): QWERTY, instead of the umlauts frequent characters of addresses and names
const LETTERS_EN = [
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "-"],
  ["q", "w", "e", "r", "t", "y", "u", "i", "o", "p", "@"],
  ["a", "s", "d", "f", "g", "h", "j", "k", "l", "'", "?"],
  ["z", "x", "c", "v", "b", "n", "m", ",", "."],
];
const LETTERS = LANGUAGE === "en" ? LETTERS_EN : LETTERS_DE;
const SYMBOLS = [
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "?"],
  ["!", "\"", "§", "$", "%", "&", "/", "(", ")", "=", "+"],
  ["@", "#", ":", ";", "-", "_", "*", "'", "€", "<", ">"],
  ["[", "]", "{", "}", "\\", "|", "~", ",", "."],
];
const UPPER = { "ß": "ẞ" };
const DOT = "•";

export function createOsk(params, api) {
  const purpose = params.purpose === "field" ? "field" : "app";
  const titleText = String(params.title || "");
  // Hidden only via params.secret (the core passes it through, shell.osk_open); the invisible
  // character before the title no longer exists since E99
  const secret = purpose === "field" && params.secret === true;
  const learnWords = !secret && params.learn !== false;
  const state = { shift: 0, symbols: false, text: String(params.initial || ""), caret: 0, reveal: false };
  state.caret = state.text.length;
  const before = h("span.osk-before");
  const afterCaret = h("span.osk-after");
  const eye = secret ? h("div.osk-eye", { "data-focus": true, dataset: { key: "reveal" } }, icon("eye"), h("span.key-hint", { text: "R3" })) : null;
  const field = h("div.osk-field" + (secret ? ".is-secret" : ""), h("div.osk-text", before, h("span.caret"), afterCaret), eye);
  const keysBox = h("div.osk-keys");
  const suggBox = h("div.osk-sugg");
  const panel = h("div.osk", { "data-bounds": true },
    purpose === "field" ? h("div.osk-title.ell", { text: titleText || S.oskTitle }) : null,
    field,
    secret ? null : suggBox,
    keysBox);
  // For input to an app the keyboard only knows what it typed itself: the word in progress
  let appWord = "";
  let keyRows = [];
  let suggKeys = [];
  let suggWords = [];
  // Own field: the page behind it is dimmed (overlay.css .osk-view.is-field)
  const el = h("div.osk-view" + (purpose === "field" ? ".is-field" : ""), panel);
  let grid = [];                 // rows of key elements, for movement with wrap-around

  if (eye) eye.addEventListener("press", (e) => { e.detail.sound = null; toggleReveal(); });

  function charOf(base) {
    if (state.symbols || !state.shift) return base;
    return UPPER[base] || base.toUpperCase();
  }

  function key(def) {
    const node = h("div.key" + (def.cls ? "." + def.cls.split(" ").join(".") : ""), { "data-focus": true, dataset: { key: def.id || def.char } },
      def.icon ? icon(def.icon) : h("span.key-label", { text: def.label !== undefined ? def.label : charOf(def.char) }),
      def.hint ? h("span.key-hint", { text: def.hint }) : null);
    node.addEventListener("press", (e) => { e.detail.sound = null; def.run ? def.run() : type(charOf(def.char)); hit(node.dataset.key); });
    return node;
  }

  // Brief mark on a key that was just used (also when a pad button did it); looked up again by id
  // because a layer change builds the keys anew
  const hitTimers = new Map();
  function hit(id) {
    if (!id) return;
    const node = [...keysBox.querySelectorAll(".key")].find((k) => k.dataset.key === id);
    if (!node) return;
    node.classList.add("is-hit");
    clearTimeout(hitTimers.get(id));
    hitTimers.set(id, setTimeout(() => { node.classList.remove("is-hit"); hitTimers.delete(id); }, 170));
  }

  function build() {
    // Focus stays at the same place of the grid, even when the layer changes
    let pos = null;
    if (nav.current && keysBox.contains(nav.current)) {
      const r = grid.findIndex((row) => row.includes(nav.current));
      if (r >= 0) pos = [r, grid[r].indexOf(nav.current)];
    }
    const set = state.symbols ? SYMBOLS : LETTERS;
    const rows = set.slice(0, 3).map((row) => row.map((char) => key({ char })));
    rows.push([
      key({ id: "shift", icon: "shift", hint: "L2", cls: "is-fn" + (state.shift === 1 ? " is-on" : state.shift === 2 ? " is-on is-lock" : ""), run: toggleShift }),
      ...set[3].map((char) => key({ char })),
      key({ id: "backspace", icon: "backspace", hint: "□", cls: "is-fn", run: backspace }),
    ]);
    rows.push([
      key({ id: "symbols", label: state.symbols ? "abc" : "@#:", hint: "L3", cls: "is-fn is-w2" + (state.symbols ? " is-on" : ""), run: toggleSymbols }),
      key({ id: "left", label: "◀", hint: "L1", cls: "is-fn", run: () => moveCaret(-1) }),
      key({ id: "space", label: S.oskSpace, hint: "△", cls: "is-fn is-w4", run: () => type(" ") }),
      key({ id: "right", label: "▶", hint: "R1", cls: "is-fn", run: () => moveCaret(1) }),
      key({ id: "more", label: "…", cls: "is-fn", run: more }),
      key({ id: "done", label: purpose === "field" ? S.oskDone : S.oskEnter, hint: "R2", cls: "is-done is-w2", run: done }),
    ]);
    keyRows = rows;
    keysBox.replaceChildren(...rows.map((row) => h("div.key-row", row)));
    setGrid();
    if (pos) nav.focus(grid[pos[0]][Math.min(pos[1], grid[pos[0]].length - 1)]);
  }

  // The eye in the field and the suggestions are the topmost "rows": Up from the digits leads there
  function setGrid() {
    grid = [...(eye ? [[eye]] : []), ...(suggKeys.length ? [suggKeys] : []), ...keyRows];
  }

  // ---------------------------------------------------------------- Suggestions
  function currentWord() {
    if (purpose === "app") return appWord;
    const m = state.text.slice(0, state.caret).match(/\S+$/);
    return m ? m[0] : "";
  }
  function refreshSuggestions() {
    if (secret) return;
    const wasHere = nav.current && suggBox.contains(nav.current);
    suggWords = suggest(currentWord());
    suggKeys = suggWords.map((w, i) => key({ id: "sugg" + i, label: w, hint: i === 0 ? "R3" : null, cls: "is-sugg", run: () => pick(w) }));
    suggBox.replaceChildren(...suggKeys);
    setGrid();
    if (wasHere) nav.focus(suggKeys[0] || keyRows[0][0]);
  }
  function pick(word) {
    const cur = currentWord();
    if (!cur) { sound.play("edge"); return; }
    sound.play("select");
    if (purpose === "app") {
      for (let i = 0; i < [...cur].length; i++) notify("osk.key", { name: "BackSpace" });
      notify("osk.type", { text: word + " " });
      appWord = "";
    }
    const head = state.text.slice(0, Math.max(0, state.caret - cur.length));
    state.text = head + word + " " + state.text.slice(state.caret);
    state.caret = head.length + word.length + 1;
    paintField();
    if (state.shift === 1) { state.shift = 0; build(); }
    refreshSuggestions();
  }

  function paintField() {
    const head = state.text.slice(0, state.caret);
    const tail = state.text.slice(state.caret);
    const hide = secret && !state.reveal;
    // One dot per character (not per code unit)
    before.textContent = hide ? DOT.repeat([...head].length) : head;
    afterCaret.textContent = hide ? DOT.repeat([...tail].length) : tail;
  }

  // ---------------------------------------------------------------- Eingabe
  function type(text) {
    sound.play("focus");
    if (purpose === "app") {
      notify("osk.type", { text });
      appWord = /\s/.test(text) ? "" : appWord + text;
    }
    state.text = state.text.slice(0, state.caret) + text + state.text.slice(state.caret);
    state.caret += text.length;
    paintField();
    // A one-time shift applies to exactly one character
    if (state.shift === 1) { state.shift = 0; build(); }
    refreshSuggestions();
  }
  function backspace() {
    sound.play("focus");
    if (purpose === "app") {
      notify("osk.key", { name: "BackSpace" });
      appWord = [...appWord].slice(0, -1).join("");
    }
    if (state.caret === 0) { if (purpose === "app") refreshSuggestions(); else sound.play("edge"); return; }
    // delete whole characters, even if they consist of two code units
    const head = [...state.text.slice(0, state.caret)];
    const removed = head.pop();
    state.text = head.join("") + state.text.slice(state.caret);
    state.caret -= removed.length;
    paintField();
    refreshSuggestions();
  }
  function moveCaret(delta) {
    if (purpose === "app") {
      notify("osk.key", { name: delta < 0 ? "Left" : "Right" });
      appWord = "";                       // the caret is somewhere else now: no word known any more
    }
    const chars = [...state.text];
    // Schreibmarke in ganzen Zeichen bewegen
    let index = [...state.text.slice(0, state.caret)].length + delta;
    if (index < 0 || index > chars.length) { sound.play("edge"); return; }
    index = Math.max(0, Math.min(chars.length, index));
    state.caret = chars.slice(0, index).join("").length;
    sound.play("focus");
    paintField();
    refreshSuggestions();
  }
  function toggleShift() { state.shift = (state.shift + 1) % 3; sound.play(state.shift ? "toggle-on" : "toggle-off"); build(); }
  function toggleSymbols() { state.symbols = !state.symbols; sound.play("tab"); build(); }
  function toggleReveal() {
    if (!secret) return;
    state.reveal = !state.reveal;
    sound.play(state.reveal ? "toggle-on" : "toggle-off");
    setIcon(eye.querySelector(".ic"), state.reveal ? "eye-off" : "eye");
    eye.classList.toggle("is-on", state.reveal);
    paintField();
  }
  function done() {
    sound.play("select");
    if (purpose === "app") {
      notify("osk.key", { name: "Return" });
      state.text = ""; state.caret = 0; paintField();       // the mirror starts over with the next line
    } else {
      if (learnWords) learn(state.text);
      notify("osk.done", { text: state.text });
    }
    api.close();
  }
  async function more() {
    const items = purpose === "field"
      ? [{ id: "clear", label: S.oskClear, icon: "trash" }]
      : [{ id: "Tab", label: S.oskTab }, { id: "Escape", label: S.oskEscape }];
    const choice = await openMenu(items, { cls: "menu-osk", layerCls: "is-clear" });
    if (choice === "clear") { state.text = ""; state.caret = 0; paintField(); refreshSuggestions(); }
    else if (choice) { notify("osk.key", { name: choice }); appWord = ""; refreshSuggestions(); }
  }

  // ---------------------------------------------------------------- Movement: within the row with wrap-around
  panel.addEventListener("nav-move", (e) => {
    const cur = e.target.closest(".key, .osk-eye");
    const r = grid.findIndex((row) => row.includes(cur));
    if (r < 0) return;
    e.preventDefault();
    const c = grid[r].indexOf(cur);
    let target = null;
    const { dir, repeat } = e.detail;
    if (dir === "left") target = grid[r][(c - 1 + grid[r].length) % grid[r].length];
    else if (dir === "right") target = grid[r][(c + 1) % grid[r].length];
    else {
      const nr = r + (dir === "down" ? 1 : -1);
      if (nr < 0 || nr >= grid.length) { sound.play("edge"); return; }
      // the key whose center is closest to its own
      const box = cur.getBoundingClientRect();
      const x = box.left + box.width / 2;
      let best = Infinity;
      for (const k of grid[nr]) {
        const b = k.getBoundingClientRect();
        const dist = x >= b.left && x <= b.right ? 0 : Math.min(Math.abs(x - b.left), Math.abs(x - b.right));
        if (dist < best) { best = dist; target = k; }
      }
    }
    if (target === cur) { sound.play("edge"); return; }
    if (target && nav.focus(target, { dir, repeat })) sound.play("focus", { repeat });
  });

  function onPad(button, ev) {
    if (ev.repeat && button !== "square" && button !== "l1" && button !== "r1") return false;
    switch (button) {
      case "square": backspace(); hit("backspace"); return true;
      case "triangle": type(" "); hit("space"); return true;
      case "l2": toggleShift(); hit("shift"); return true;
      case "l3": toggleSymbols(); hit("symbols"); return true;
      case "r3":
        if (secret) toggleReveal();
        else if (suggWords.length) pick(suggWords[0]);
        else sound.play("edge");
        return true;
      case "l1": moveCaret(-1); hit("left"); return true;
      case "r1": moveCaret(1); hit("right"); return true;
      case "r2": case "options": hit("done"); done(); return true;
      default: return false;
    }
  }

  // The physical keyboard types into the field (the pad needs the keys on the screen, a keyboard does not): letters, digits and symbols are
  // typed as they are, Backspace deletes, and once something was typed, Enter is "Done". The arrow keys and the mouse give the keys on the
  // screen back to Enter. Captured before main.js turns the keys into pad buttons (q, e, o, p ... would otherwise be buttons, not letters).
  let typedByKeyboard = false;
  function physicalKey(e) {
    if (!el.isConnected) { window.removeEventListener("keydown", physicalKey, true); return; }
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (e.key.length === 1) {
      e.preventDefault(); e.stopImmediatePropagation();
      typedByKeyboard = true;
      type(e.key);
    } else if (e.key === "Backspace") {
      e.preventDefault(); e.stopImmediatePropagation();
      typedByKeyboard = true;
      backspace(); hit("backspace");
    } else if (e.key === "Enter" && typedByKeyboard) {
      e.preventDefault(); e.stopImmediatePropagation();
      hit("done"); done();
    } else if (e.key.startsWith("Arrow") || e.key === "Tab") {
      typedByKeyboard = false;
    }
  }
  window.addEventListener("keydown", physicalKey, true);
  el.addEventListener("pointerdown", () => { typedByKeyboard = false; });

  build();
  paintField();
  // Start on "g": middle of the keyboard, short paths in all directions
  keyRows[2][4].setAttribute("data-focus-default", "");
  if (!secret) loadWords().then(refreshSuggestions);
  return { el, onPad, get text() { return state.text; } };
}
