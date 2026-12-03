import { h } from "../core/dom.js";
import { call, on } from "../core/bridge.js";
import { S } from "../core/strings.js";
import { dialog, messageDialog } from "./dialog.js";
import { askText } from "./osk-input.js";
import { nav } from "../core/nav.js";

async function qrSvg(url) {
  const r = await call("accounts.steam.qr", { url }).catch(() => null);
  if (!r || !r.ok) return { node: null, message: (r && r.message) || "" };
  const svg = new DOMParser().parseFromString(r.svg, "image/svg+xml").documentElement;
  svg.setAttribute("class", "ac-login-qr");
  return { node: document.importNode(svg, true), message: "" };
}

const field = (label) => h("div.btn.is-secondary.ac-field", { "data-focus": true }, h("span.btn-label.ell", { text: label }));

export async function openSteamLogin() {
  const can = await call("accounts.steam.canSwitch").catch(() => null);
  if (!can || !can.ok) {
    await messageDialog({ title: S.acLoginTitle, text: (can && can.message) || S.acLoginBlocked });
    return false;
  }
  let username = "";
  let password = "";
  let mode = "qr";
  let ended = false;
  let qrSeq = 0;
  const handle = {};

  const status = h("div.ac-login-status");
  const qrBox = h("div.ac-login-qrbox", h("span.skel-bar", { style: "--skel-w:100%;height:28rem" }));
  const userBtn = field(S.acLoginUserPlaceholder);
  const passBtn = field(S.acLoginPassPlaceholder);
  const signIn = h("div.btn.ac-action", { "data-focus": true }, h("span.btn-label", { text: S.acLoginSignIn }));
  const cancelBtn = h("div.btn.is-secondary.ac-action", { "data-focus": true }, h("span.btn-label", { text: S.cancel }));
  const refresh = () => {
    userBtn.firstChild.textContent = username || S.acLoginUserPlaceholder;
    passBtn.firstChild.textContent = password ? "•".repeat(Math.min(password.length, 24)) : S.acLoginPassPlaceholder;
    userBtn.classList.toggle("is-empty", !username);
    passBtn.classList.toggle("is-empty", !password);
  };

  async function begin(next, params = {}) {
    mode = next;
    const r = await call("accounts.steam.login.start", { mode: next, ...params }).catch((e) => ({ ok: false, message: e && e.message }));
    if (ended) return;
    if (!r || !r.ok) { status.textContent = (r && r.message) || S.acLoginBlocked; return false; }
    status.textContent = next === "qr" ? "" : S.acLoginWaiting;
    return true;
  }

  refresh();
  userBtn.addEventListener("press", async () => {
    const v = await askText({ title: S.acLoginUser, initial: username, learn: false });
    if (v !== null) { username = v.trim(); refresh(); }
  });
  passBtn.addEventListener("press", async () => {
    const v = await askText({ title: S.acLoginPass, secret: true });
    if (v !== null) { password = v; refresh(); }
  });
  signIn.addEventListener("press", () => {
    if (!username || !password) { status.textContent = S.acLoginNeedBoth; return; }
    begin("password", { username, password });
  });
  cancelBtn.addEventListener("press", () => handle.close("cancel"));

  const off = on("accounts.steam.login", async (ev) => {
    if (!ev || ended) return;
    if (ev.step === "qr") {
      if (mode !== "qr") return;
      const mine = ++qrSeq;
      const q = await qrSvg(ev.qr);
      if (mine !== qrSeq || ended || mode !== "qr") return;
      qrBox.replaceChildren(...(q.node ? [q.node] : []));
      status.textContent = q.node ? "" : q.message;
    } else if (ev.step === "scanned" || ev.step === "waiting") showApprove();
    else if (ev.step === "guard") {
      if (ev.guardType === "device_confirmation") showApprove();
      else {
        showForm();
        status.textContent = ev.guardType === "email" ? S.acLoginCodeEmail : S.acLoginCodeDevice;
        const code = await askText({ title: S.acLoginCodeTitle, secret: false, learn: false });
        if (ended) return;
        if (code) call("accounts.steam.login.input", { text: code });
        else call("accounts.steam.login.cancel");
      }
    } else if (ev.step === "done") { ended = true; handle.close("done"); }
    else if (ev.step === "failed") {
      showForm();
      if (ev.error !== "cancelled") status.textContent = ev.message || S.acLoginFailedTitle;
      setTimeout(() => { if (!ended) begin("qr"); }, 1200);
    }
  });

  const formView = h("div.ac-login",
    h("div.ac-login-left",
      h("div.ac-login-label", { text: S.acLoginByName }), userBtn,
      h("div.ac-login-label", { text: S.acLoginPassLabel }), passBtn,
      h("div.ac-login-actions", signIn, cancelBtn)),
    h("div.ac-login-right", h("div.ac-login-label", { text: S.acLoginByQr }), qrBox),
    h("div.ac-login-status-row", status));
  const approveCancel = h("div.btn.is-secondary.ac-approve-cancel", { "data-focus": true }, h("span.btn-label", { text: S.cancel }));
  approveCancel.addEventListener("press", () => call("accounts.steam.login.cancel"));
  const approveView = h("div.ac-approve", h("div.ac-approve-title", { text: S.acLoginApproveTitle }),
    h("div.ac-approve-text", { text: S.acLoginApproveText }), h("span.skel-bar", { style: "--skel-w:40%" }), approveCancel);
  const content = h("div.ac-login-wrap", formView);
  let approving = false;
  const showApprove = () => {
    if (approving) return;
    approving = true;
    content.replaceChildren(approveView);
    setTimeout(() => nav.focus(approveCancel), 60);
  };
  const showForm = () => {
    if (!approving) return;
    approving = false;
    content.replaceChildren(formView);
    setTimeout(() => nav.focus(userBtn), 60);
  };
  const shown = dialog({ title: S.acLoginTitle, content, handle, wide: true, buttons: [] });
  begin("qr");
  setTimeout(() => nav.focus(userBtn), 80);
  const result = await shown;
  ended = true;
  off();
  if (result !== "done") await call("accounts.steam.login.cancel").catch(() => {});
  return result === "done";
}
