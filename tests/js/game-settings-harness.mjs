import fs from "node:fs";
import vm from "node:vm";
let src = fs.readFileSync(process.argv[2], "utf8");
src = src.replace(/^import .*$/gm, "").replace("export default", "globalThis.__screen =");
const store = new Map();
const calls = [];
const sandbox = {
  console, localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, v) },
  call: async (m, p) => {
    calls.push(m);
    if (m === "lib.get") return { entry: { id: "steam:1", title: "G", source: "steam", options: {}, kind: "game" }, choices: { aurelia: true }, globals: {} };
    if (m === "store.manage") { await new Promise((r) => setTimeout(r, 300)); return process.argv[3] === "offline" ? { ok: true, branches: [], branch: "", dlc: [], libraries: [], current: "" } : { ok: true, branches: ["public"], branch: "public", dlc: [{ id: 5, name: "D", size: 1, enabled: true }], libraries: [], current: "" }; }
    if (m === "perf.get") return { fpsLimits: [30, 60] };
    return {};
  },
  on: () => () => {}, after: () => {}, router: { register() {} }, S: new Proxy({}, { get: (_, k) => String(k) }), fmt: (t) => String(t),
  adjustLogo() {}, hasLogo: () => false, logoValue: () => "",
  createPageScreen: (source) => ({ source }),
  setTimeout, clearTimeout, Promise, JSON, Object, Array, Number, String, Math, Set, Map, Date, Error,
};
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
const screen = sandbox.__screen.create({ id: "steam:1", title: "G" });
if (process.argv[4]) store.set("vorbis.gs.manage.steam:1", process.argv[4]);
const early = [];
const t0 = Date.now();
const page = await screen.source.fetch("steam:1", (p) => early.push([Date.now() - t0, p.rows.length]));
console.log(JSON.stringify({ earlyAt: early[0] && early[0][0], earlyRows: early[0] && early[0][1], finalRows: page.rows.length, finalAt: Date.now() - t0, cached: store.size, saved: store.get("vorbis.gs.manage.steam:1") || null, calls }));
