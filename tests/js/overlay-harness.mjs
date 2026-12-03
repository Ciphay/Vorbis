import fs from "node:fs";
import vm from "node:vm";
let src = fs.readFileSync(process.argv[2], "utf8");
src = src.replace(/^import .*$/gm, "").replace(/^export function/gm, "function");
const sent = [];                 // what the page tells the core
const handlers = {};
const pending = [];              // after(...) callbacks: run when the test says the animations are over
class El {
  constructor() { this.classList = { add() {} }; this.dataset = {}; this.inert = false; this.removed = false; }
  remove() { this.removed = true; }
}
const host = { append() {} };
const makeView = (name) => (params, api) => ({ el: new El(), onPad: () => false, name, api });
const views = {};
const sandbox = {
  console, JSON, Set, Array, String,
  after: (_v, fn) => { pending.push(fn); },
  enter() {}, on: (ev, fn) => { handlers[ev] = fn; }, notify: (m, p) => sent.push([m, p]),
  nav: { pushScope: () => ({}), popScope() {}, dropScope() {} }, sound: { play() {} }, endingShown: () => false,
  document: { dispatchEvent() {} }, Event: class {}, window: {},
  createControlCenter: (p, api) => (views.cc = makeView("cc")(p, api)), createScreens: (p, api) => (views.screens = makeView("screens")(p, api)),
  createOsk: makeView("osk"), createConfirm: makeView("confirm"), createDisconnected: makeView("disconnected"),
  createQuitProgress: makeView("quit-progress"), createSaver: makeView("saver"), createWeb: makeView("web"),
};
vm.createContext(sandbox);
vm.runInContext(src + "\nglobalThis.__api = { init, open, top: () => top() };", sandbox);
sandbox.__api.init(host);
const open = (view, serial) => handlers["overlay.open"]({ view, params: {}, serial });
const animationsOver = () => { while (pending.length) pending.shift()(); };
const out = {};
// the sequence of the report: Control Center -> Settings (screens) -> Control Center over it -> close the Control Center -> back out of Settings
open("screens", 2);
open("cc", 3);
views.cc.api.close();                       // the Control Center closes on its own (B / PS)
animationsOver();
out.afterCcClosed = sent.filter(([m]) => m === "overlay.close").map(([, p]) => p);
out.topAfterCcClosed = sandbox.__api.top() && sandbox.__api.top().name;
// the core answers the close by showing the view below again
open("screens", 2);
views.screens.api.close();                  // back out of Settings
animationsOver();
out.afterScreensClosed = sent.filter(([m]) => m === "overlay.close").map(([, p]) => p);
console.log(JSON.stringify(out));
