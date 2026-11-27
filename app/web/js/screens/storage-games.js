// Installed games per drive (Settings › Storage › "Installed with this console"). storage.games returns
// the drives with their games; L1/R1 switch the drive, the sizes of individual folders arrive later
// (event storage.games.changed).
import { h, sizeText } from "../core/dom.js";
import { confirm } from "../components/dialog.js";
import { openMenu } from "../components/menu.js";
import { toast } from "../components/toast.js";
import { call, on } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { sound } from "../core/sound.js";
import { S, fmt } from "../core/strings.js";
import { createListScreen } from "./file-browser.js";

function create() {
  const screen = createListScreen({
    title: S.sgTitle,
    hints: [["btn-triangle", S.sgOptions], ["L1 / R1", S.sgSwitch], ["btn-circle", S.hintBack]],
    handlers: { emptyText: S.sgEmpty },
  });
  // Bar between the title and the line below it: used (filled) and free space of the disk shown
  const barFill = h("i");
  const bar = h("div.sg-bar.progress", barFill);
  const subEl = screen.el.querySelector(".flow-sub");
  screen.el.insertBefore(bar, subEl);
  screen.el.classList.add("has-bar");
  let disks = [];
  let at = 0;
  let serial = 0;

  function paint() {
    const disk = disks[at];
    if (!disk) {
      screen.setSub("");
      screen.list.setRows([]);
      return;
    }
    const where = disks.length > 1 ? fmt(S.sgDisk, { label: disk.label, n: at + 1, total: disks.length }) : disk.label;
    const off = disk.mounted === false;
    const used = disk.total > 0 ? Math.max(0, Math.min(1, disk.used / disk.total)) : 0;
    bar.style.setProperty("--p", String(off ? 0 : used));
    bar.classList.toggle("is-full", used > 0.9);
    screen.setHints(off ? [["OPTIONS", S.sgMountHint], ["L1 / R1", S.sgSwitch], ["btn-circle", S.hintBack]]
      : [["btn-triangle", S.sgOptions], ["L1 / R1", S.sgSwitch], ["btn-circle", S.hintBack]]);
    if (off) {
      screen.setSub(fmt(S.sgSubOff, { disk: where, total: sizeText(disk.total) }));
      screen.list.setRows([{ id: "_off", type: "info", label: S.sgNotMounted, icon: "storage", hint: S.sgMountText, value: sizeText(disk.total) }]);
      nav.ensure();
      return;
    }
    screen.setSub(fmt(S.sgSub, { disk: where, free: sizeText(disk.free), total: sizeText(disk.total) }));
    screen.list.setRows(disk.games.map((g) => ({
      id: g.id, type: "info", label: g.title, icon: "gamepad",
      value: g.bytes ? sizeText(g.bytes) : g.pending ? S.sgMeasuring : "", game: g,
    })));
    nav.ensure();
  }

  async function load() {
    const mine = ++serial;
    screen.list.setLoading();
    let result = null;
    try { result = await call("storage.games"); } catch (e) { result = null; }
    if (mine !== serial) return;
    const keep = disks[at] && disks[at].key;
    disks = (result && result.disks) || [];
    at = Math.max(0, disks.findIndex((d) => d.key === keep));
    paint();
  }

  function step(delta) {
    const next = at + delta;
    if (next < 0 || next >= disks.length) { sound.play("edge"); return; }
    at = next;
    sound.play("tab");
    paint();
  }

  const say = (body, ok = true) => toast({ title: S.sgTitle, body, icon: ok ? "check" : "warn", sound: ok ? false : "error" });

  // Triangle on a game: uninstall, move to another drive, verify files
  async function options(game) {
    if (!game.manage) { say(S.sgNotManaged, false); return; }
    const id = String(game.id).split(":")[1] || "";
    const choice = await openMenu([
      { id: "verify", label: S.sgMenuVerify, icon: "check" },
      { id: "move", label: S.sgMenuMove, icon: "storage" },
      { id: "uninstall", label: S.sgMenuUninstall, icon: "trash" },
    ], { cls: "menu-center", title: game.title });
    if (!choice) return;
    let r = null;
    try {
      if (choice === "verify") {
        r = await call("store.manage", { store: "steam", id, title: game.title, op: "verify" });
      } else if (choice === "move") {
        const targets = [];
        for (const d of disks) for (const lib of d.libs || []) if (lib !== game.lib) targets.push({ id: lib, label: fmt(S.sgMoveTo, { disk: d.label, path: lib, free: sizeText(d.free) }), icon: "storage" });
        if (!targets.length) { say(S.sgNoOther, false); return; }
        const dest = await openMenu(targets, { cls: "menu-center", title: S.sgMenuMove });
        if (!dest) return;
        r = await call("store.manage", { store: "steam", id, title: game.title, op: "move", value: dest });
      } else if (choice === "uninstall") {
        const yes = await confirm({ title: fmt(S.uninstallTitle, { title: game.title }), text: S.uninstallText, ok: S.uninstallOk });
        if (!yes) return;
        r = await call("store.uninstall", { store: "steam", id, title: game.title });
      }
    } catch (e) { say(e.message || S.errorGeneric, false); return; }
    say((r && r.message) || S.errorGeneric, !!(r && r.ok));
  }

  async function mountCurrent() {
    const disk = disks[at];
    if (!disk || disk.mounted !== false) return;
    toast({ title: S.sgTitle, body: S.sgMounting, icon: "storage", sound: false });
    let r = null;
    try { r = await call("storage.mount", { device: disk.device }); } catch (e) { r = { ok: false, message: e.message }; }
    say((r && r.message) || S.errorGeneric, !!(r && r.ok));
    if (r && r.ok) load();
  }

  const off = on("storage.games.changed", () => { if (disks.length) load(); });
  const offLib = on("lib.changed", () => { if (disks.length) load(); });
  load();
  return {
    el: screen.el,
    onShow() { nav.ensure(); },
    onPad(button, ev) {
      if (ev && ev.repeat) return false;
      if (button === "options" && disks[at] && disks[at].mounted === false) { mountCurrent(); return true; }
      if (button === "triangle") {
        const row = nav.current ? screen.list.rowOf(nav.current) : null;
        if (row && row.game) options(row.game);
        return true;
      }
      if (button === "l1") { step(-1); return true; }
      if (button === "r1") { step(1); return true; }
      return false;
    },
    destroy() { off(); offLib(); },
  };
}

export const screens = [{ id: "storage-games", create }];
export default screens[0];
