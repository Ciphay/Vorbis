import fs from "node:fs";
import vm from "node:vm";
let src = fs.readFileSync(process.argv[2], "utf8");
src = src.replace(/^import .*$/gm, "").replace(/^export /gm, "");
const sandbox = { S: new Proxy({}, { get: (_, k) => "T:" + String(k) }), console };
vm.createContext(sandbox);
vm.runInContext(src + "\nglobalThis.api = { STEAM_LOGIN_ID, steamLoginTile, withSteamLoginTile };", sandbox);
const { STEAM_LOGIN_ID, steamLoginTile, withSteamLoginTile } = sandbox.api;
const base = { kind: "app", system: true, installed: true };
const list = [{ id: "sys:store" }, { id: "steam:1", kind: "game" }];
const out = {
  id: STEAM_LOGIN_ID,
  tile: steamLoginTile(base),
  signedOut: withSteamLoginTile(list, true, base).map((e) => e.id),
  signedIn: withSteamLoginTile(list, false, base).map((e) => e.id),
  untouched: list.length,
};
console.log(JSON.stringify(out));
