// Installation in progress of a Steam game (via Aurelia): comes from sys.state.store_jobs {store:"steam", id:"<appid>", percent,
// state, text, speed}. Used by the Home block (small bar at the bottom), by the game page (bar) and by the button (Install → Cancel).
import { store } from "../core/store.js";

const ACTIVE = new Set(["queued", "downloading", "cancelling"]);

export function installJobFor(entry) {
  const m = entry && /^steam:(\d+)$/.exec(entry.id || "");
  if (!m) return null;
  const job = (store.state.store_jobs || []).find((j) => j && j.store === "steam" && String(j.id) === m[1] && ACTIVE.has(j.state));
  return job || null;
}

export function installPercent(job) {
  return Math.max(0, Math.min(100, Number(job && job.percent) || 0));
}

export function installText(job) {
  if (!job) return "";
  const speed = Number(job.speed) || 0;
  const rate = speed > 0 ? " · " + (speed >= 1e6 ? (speed / 1e6).toFixed(1) + " MB/s" : Math.round(speed / 1e3) + " kB/s") : "";
  return (job.text ? job.text + " · " : "") + installPercent(job) + " %" + rate;
}
