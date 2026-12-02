import fs from "node:fs";
import vm from "node:vm";
let src = fs.readFileSync(process.argv[2], "utf8");
src = src.replace(/^import .*$/gm, "").replace(/^export function/gm, "function");
const classes = new Set();
const handlers = {};
let clock = 0;
const timers = [];
const sandbox = {
  document: {
    documentElement: { classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) } },
    addEventListener: (type, fn) => { (handlers[type] = handlers[type] || []).push(fn); },
  },
  performance: { now: () => clock },
  nav: { isFocusable: () => false, focus() {}, current: null },
  notify() {}, isMock: false,
  window: {},
  setTimeout: (fn, ms) => { timers.push({ at: clock + ms, fn }); return timers.length; },
  clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].fn = null; },
  Math,
};
vm.createContext(sandbox);
vm.runInContext(src + "\nglobalThis.__enable = enablePointer;", sandbox);
sandbox.__enable();
const fire = (type, ev) => (handlers[type] || []).forEach((fn) => fn({ target: { closest: () => null }, preventDefault() {}, ...ev }));
const advance = (ms) => { clock += ms; timers.filter((t) => t.fn && t.at <= clock).forEach((t) => { const f = t.fn; t.fn = null; f(); }); };
const out = {};
out.before = classes.has("has-mouse");
fire("mousemove", { movementX: 3, movementY: 0 });
out.afterMove = classes.has("has-mouse");
advance(2000);
out.stillAt2s = classes.has("has-mouse");
fire("mousemove", { movementX: 1, movementY: 1 });
advance(2000);
out.stillAfterNewMove = classes.has("has-mouse");
advance(4000);
out.hiddenAfterIdle = !classes.has("has-mouse");
fire("click", {});
out.afterClick = classes.has("has-mouse");
console.log(JSON.stringify(out));
