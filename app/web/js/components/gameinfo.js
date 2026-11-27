// Steam details for an entry (E123): the core's game.info, game.news, game.trailer, remembered briefly per entry.
// The core keeps the answers on disk itself (details 1 day, news 3 hours); this is only about
// Home and the game page not putting a job into the worker thread every time when switching back and forth.
// An answer without details ({ok: false, reason}) is remembered for a shorter time: "no network" should not stick for long.
import { call } from "../core/bridge.js";

const KEEP_MS = 10 * 60 * 1000;
const KEEP_FAIL_MS = 60 * 1000;
const MAX = 40;
const memo = new Map();           // "<method> <id>" -> {at, keep, promise}

// Remember the core's answer under key (also for the trophies, components/trophies.js). The promise never rejects: an error
// becomes {ok: false, reason: "error"} and is not remembered, an answer without details only for keepFail milliseconds.
export function memoCall(cache, key, method, params, { keep, keepFail, max }) {
  const now = Date.now();
  const hit = cache.get(key);
  if (hit && now - hit.at < hit.keep) return hit.promise;
  const item = { at: now, keep, promise: null };
  item.promise = call(method, params).then((r) => {
    if (!r || r.ok === false) item.keep = keepFail;
    return r || { ok: false };
  }, (e) => {
    item.keep = 0;
    return { ok: false, reason: "error", message: (e && e.message) || "" };
  });
  cache.set(key, item);
  while (cache.size > max) cache.delete(cache.keys().next().value);
  return item.promise;
}

function ask(method, id, extra) {
  const params = extra ? { ...extra } : { id };
  return memoCall(memo, method + " " + (extra ? JSON.stringify(params) : id), method, params,
    { keep: KEEP_MS, keepFail: KEEP_FAIL_MS, max: MAX });
}

// Steam details exist only for games (system tiles and apps are not even asked)
export function wantsInfo(entry) {
  return !!(entry && entry.id && !entry.system && entry.kind === "game");
}

export const gameInfo = (id) => ask("game.info", id);
export const gameNews = (id) => ask("game.news", id);
export const gameTrailer = (id) => ask("game.trailer", id);
// Store (E132): trailers for a Steam app ID without an entry; movie: one from game.trailers, full: large up to 1080p
export const storeTrailers = (appid) => ask("game.trailers", "", { appid });
export const storeTrailer = (appid, movie, full = false) => ask("game.trailer", "", { appid, movie, full });
