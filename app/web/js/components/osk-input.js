// Text input through the on-screen keyboard: one path for all fields on the page (E99). Previously
// every screen rebuilt osk.open itself, and the installer lacked secret: the archive password
// appeared in plain text on the TV and ended up in the learned words (E95).
//   secret   password or key: the keyboard masks the input, shows no suggestions
//            and learns nothing. A masked field always starts empty (the old value never reaches the page).
//   learn    false: open, with suggestions, but the keyboard remembers nothing (app ID, E100)
// osk.open {purpose: "field"} replies only once the keyboard closes: {text, cancelled}.
// Result: the typed text or null (cancelled). If the call fails, askText throws; whoever
// wants to show an error catches it themselves.
import { call } from "../core/bridge.js";

export async function askText({ title = "", initial = "", secret = false, learn = true } = {}) {
  const hidden = !!secret;          // only masked when explicitly requested; if secret is missing, the field is open
  const result = await call("osk.open", {
    purpose: "field", secret: hidden, title: String(title || ""), learn: learn !== false,
    initial: hidden || initial === null || initial === undefined ? "" : String(initial),
  });
  return result && !result.cancelled && typeof result.text === "string" ? result.text : null;
}
