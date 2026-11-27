// Bridge between the UI and the Python core.
//   couch.call(method, params) -> promise with the result (rejected with Error{error, message})
//   couch.on(event, fn)        -> Abmelde-Funktion
// Python calls window.__couch.dispatch(event, payload).
// If the core is missing (page runs outside the couch WebView) or ?mock=1 is in the URL,
// the fake from dev/mock-backend.js answers instead.

const query = new URLSearchParams(location.search);
export const role = ["overlay", "toast"].includes(query.get("role")) ? query.get("role") : "home";
export const params = query;

const native = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.couch;
export const isMock = !native || query.has("mock");

const listeners = new Map();   // event -> set of functions
const anyListeners = new Set();

function emit(event, payload) {
  const data = payload === undefined || payload === null ? {} : payload;
  for (const fn of [...(listeners.get(event) || [])]) {
    try { fn(data, event); } catch (e) { console.error("Ereignis " + event + ": " + (e && e.stack || e)); }
  }
  for (const fn of [...anyListeners]) {
    try { fn(event, data); } catch (e) { console.error("Ereignis " + event + ": " + (e && e.stack || e)); }
  }
  return true;
}

export function on(event, fn) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(fn);
  return () => listeners.get(event).delete(fn);
}

// All events (for the router, which passes them on to the screens)
export function onAny(fn) {
  anyListeners.add(fn);
  return () => anyListeners.delete(fn);
}

export class RpcError extends Error {
  constructor(error, message, method) {
    super(message || error || "Fehler");
    this.name = "RpcError";
    this.error = error || "Error";
    this.method = method;
  }
}

let mockReady = null;
function mock() {
  if (!mockReady) {
    mockReady = import("../../dev/mock-backend.js").then((m) => m.createMock({ role, emit, query }));
  }
  return mockReady;
}

async function callNative(method, callParams) {
  let raw;
  try {
    raw = await native.postMessage(JSON.stringify({ method, params: callParams }));
  } catch (e) {
    throw new RpcError("BridgeError", String(e && e.message || e), method);
  }
  let reply;
  try { reply = typeof raw === "string" ? JSON.parse(raw) : raw; } catch (e) {
    throw new RpcError("BridgeError", "Unlesbare Antwort auf " + method, method);
  }
  if (!reply || reply.ok !== true) {
    throw new RpcError(reply && reply.error, reply && reply.message, method);
  }
  return reply.result === undefined ? null : reply.result;
}

async function callMock(method, callParams) {
  const backend = await mock();
  // Test helper only for the fake (tools/web-shot, js: step): window.__couchFail =
  // {"store.list": "Timeout"} makes this method fail with the error until the entry is removed
  const forced = window.__couchFail && window.__couchFail[method];
  if (forced) throw new RpcError(String(forced), "Attrappe: " + method + " antwortet nicht.", method);
  // Via JSON, so that the fake has the same limits as the real path (no object references)
  let result;
  try {
    result = await backend.call(method, JSON.parse(JSON.stringify(callParams)));
  } catch (e) {
    throw new RpcError(e.error || e.name, e.message, method);
  }
  return result === undefined ? null : JSON.parse(JSON.stringify(result));
}

export function call(method, callParams = {}) {
  return isMock ? callMock(method, callParams) : callNative(method, callParams);
}

// Call whose failure must not stop operation (heartbeat, log)
export function notify(method, callParams = {}) {
  return call(method, callParams).catch(() => null);
}

export const couch = { call, on, onAny, notify, role, isMock };
window.couch = couch;
window.__couch = { dispatch: emit };
if (isMock) mock();
