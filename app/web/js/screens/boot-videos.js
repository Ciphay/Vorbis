// Selection of a boot or suspend video from the community collection steamdeckrepo.com (E130). Screen
// boot-videos {kind: "boot"|"suspend"}, opened from Settings › Home screen (settings/home.py). Registered by
// components/intro.js (main.js always loads it). Grid of five 16:10 columns (the videos are made for the Steam Deck)
// with thumbnail, title, length, downloads and author; sorting Popular (most downloads) or New. If focus
// rests PREVIEW_MS on a video, its preview plays once, muted, in the tile (not with "reduce motion").
//   Cross      load and use this video (video.choose; progress via video.progress)
//   Triangle   change sorting (also L1/R1)      Circle   back
// The list comes from the core page by page (video.list, twelve per page); the next page as soon as focus is in the
// last row. The page loads thumbnails and preview videos directly from cdn.steamdeckrepo.com (the core has
// checked the addresses); only the core downloads the video itself.
import { h, hint, icon } from "../core/dom.js";
import { call } from "../core/bridge.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { sound } from "../core/sound.js";
import { store } from "../core/store.js";
import { S, fmt } from "../core/strings.js";
import { toast } from "../components/toast.js";

const COLS = 5;
const ROWS_SHOWN = 3;
const PREVIEW_MS = 900;
const RETRY_MS = 10000;           // after an error while loading more, earliest this late to try again
const SORTS = ["popular", "new"];

function create(params = {}) {
  const kind = params.kind === "suspend" ? "suspend" : "boot";
  const state = { posts: [], sort: SORTS.includes(params.sort) ? params.sort : "popular", page: 0, more: true, loading: false,
    loaded: false, failed: "", chosen: "", top: 0, busy: "", stale: false, retryAt: 0 };
  const titleEl = h("h1.flow-title.ell", { text: kind === "boot" ? S.bvTitleBoot : S.bvTitleSuspend });
  const subEl = h("div.flow-sub.ell");
  const sortLabel = h("span.btn-label");
  const sortBtn = h("div.btn.is-secondary.gal-filter", { "data-focus": true, "data-nav-down": ".bv-shot[data-focus-default]" },
    icon("sort"), sortLabel);
  const grid = h("div.gal-grid.bv-grid", { "data-scroll": true });
  const view = h("div.gal-view.bv-view", { "data-focus-group": true }, grid);
  const empty = h("div.gal-empty", { hidden: true });
  const hints = h("div.hints", hint("btn-cross", S.bvHintChoose), hint("btn-triangle", S.bvHintSort), hint("btn-circle", S.hintBack));
  const credit = h("div.bv-credit.ell", { text: S.bvCredit });
  const el = h("div.flow.gal.bv", titleEl, subEl, sortBtn, view, empty, credit, hints);
  let serial = 0;
  let closed = false;
  let previewTimer = null;
  let preview = null;             // {shot, video}

  const sortName = (id) => (id === "new" ? S.bvSortNew : S.bvSortPopular);

  function meta(post) {
    const parts = [fmt(S.bvSeconds, { n: Math.max(1, Math.round(Number(post.duration) || 0)) })];
    parts.push(fmt(S.bvDownloads, { n: (Number(post.downloads) || 0).toLocaleString(S.locale) }));
    if (post.author) parts.push(post.author);
    return parts.join(" · ");
  }

  function cell(post) {
    const img = h("img", { alt: "", decoding: "async" });
    img.addEventListener("load", () => img.parentElement.classList.add("has-img"));
    if (post.thumb) img.src = post.thumb;
    const bar = h("div.bv-bar", { hidden: true }, h("div.progress.is-plain", h("i")));
    const shot = h("div.gal-shot.bv-shot", { "data-focus": true },
      h("div.gal-pic", img, icon("film", "gal-ph")), h("span.gal-mark", { hidden: post.id !== state.chosen, text: S.bvChosen }), bar);
    shot.post = post;
    return h("div.gal-cell.bv-cell", shot,
      h("div.gal-cap", h("div.gal-cap-title.ell", { text: post.title }), h("div.gal-cap-date.ell", { text: meta(post) })));
  }

  function paintSub() {
    if (state.failed) subEl.textContent = state.failed;
    else if (!state.loaded) subEl.textContent = S.setLoading;
    else subEl.textContent = fmt(S.bvSub, { sort: sortName(state.sort), n: state.posts.length }) + (state.stale ? " · " + S.bvStale : "");
    sortLabel.textContent = S.bvSort + ": " + sortName(state.sort);
  }

  // The focus row stays within the three fully visible ones; in the last loaded row the next page is loaded
  function scrollTo(shot) {
    const shots = [...grid.querySelectorAll(".bv-shot")];
    const index = shot ? shots.indexOf(shot) : -1;
    if (index < 0) state.top = 0;
    else {
      const row = Math.floor(index / COLS);
      if (row < state.top) state.top = row;
      else if (row > state.top + ROWS_SHOWN - 1) state.top = row - ROWS_SHOWN + 1;
      if (row >= Math.floor((shots.length - 1) / COLS) && state.more && !state.loading && Date.now() >= state.retryAt) load(false);
    }
    grid.style.setProperty("--top", state.top);
  }

  async function load(fresh) {
    const mine = fresh ? ++serial : serial;
    if (fresh) { state.posts = []; state.page = 0; state.more = true; state.failed = ""; state.loaded = false; grid.replaceChildren(); paintSub(); }
    if (!state.more) return;
    state.loading = true;
    let r = null;
    try { r = await call("video.list", { kind, sort: state.sort, page: state.page + 1 }); } catch (e) { r = { ok: false, message: e && e.message }; }
    if (mine !== serial || closed) return;
    state.loading = false;
    state.loaded = true;
    if (!r || r.ok === false) {
      if (!state.posts.length) {
        state.failed = (r && r.message) || S.errorGeneric;
        state.more = false;
      } else {
        // Hiccup while loading more: do not give up forever (the list would seem complete), after RETRY_MS
        // on the next step in the last row once more
        state.retryAt = Date.now() + RETRY_MS;
        toast((r && r.message) || S.errorGeneric);
      }
    } else {
      state.page = r.page || state.page + 1;
      state.more = !!r.more;
      state.chosen = r.chosen || state.chosen;
      state.stale = !!r.stale;
      const known = new Set(state.posts.map((p) => p.id));
      const fresh2 = (r.posts || []).filter((p) => p && p.id && !known.has(p.id));
      state.posts.push(...fresh2);
      grid.append(...fresh2.map(cell));
      if (!grid.querySelector("[data-focus-default]") && grid.firstChild) grid.firstChild.firstChild.setAttribute("data-focus-default", "");
      [...grid.querySelectorAll(".bv-shot")].forEach((s, i) => { if (i < COLS) s.setAttribute("data-nav-up", ".gal-filter"); });
    }
    paintSub();
    empty.hidden = state.posts.length > 0;
    empty.textContent = state.failed || S.bvEmpty;
    const inside = nav.current && (grid.contains(nav.current) || nav.current === sortBtn);
    if (!inside || (nav.current === sortBtn && fresh && grid.firstChild)) {
      if (grid.firstChild) nav.focus(grid.firstChild.firstChild); else nav.focus(sortBtn);
    }
    nav.ensure();
  }

  // ---------------------------------------------------------------- Vorschau
  function stopPreview() {
    clearTimeout(previewTimer);
    previewTimer = null;
    if (!preview) return;
    const { video } = preview;
    try { video.pause(); } catch (e) { /* already off */ }
    video.removeAttribute("src");
    video.load();
    video.remove();
    preview = null;
  }

  function planPreview(shot) {
    stopPreview();
    const post = shot && shot.post;
    if (!post || !post.preview || store.ui.reduceMotion || !store.visible) return;
    previewTimer = setTimeout(() => {
      if (nav.current !== shot || closed || !store.visible || router.top.inst.el !== el) return;
      // Play once, then back to the thumbnail: loop (rewinding) hung the WebKitGTK 2.54 web process in invisible
      // Gamescope (blob with WebM, seen 2026-10-27)
      const video = h("video.bv-preview", { muted: true, playsinline: true, preload: "auto", disablepictureinpicture: true });
      video.muted = true;
      video.addEventListener("playing", () => video.classList.add("is-on"));
      video.addEventListener("ended", () => { if (preview && preview.video === video) stopPreview(); });
      // Directly from cdn.steamdeckrepo.com (no fetch: the page there does not allow foreign readers); if that fails, the
      // thumbnail stays
      video.addEventListener("error", () => { if (preview && preview.video === video) stopPreview(); });
      video.src = post.preview;
      shot.querySelector(".gal-pic").append(video);
      preview = { shot, video };
      video.play().catch(() => { if (preview && preview.video === video) stopPreview(); });
    }, PREVIEW_MS);
  }

  // ---------------------------------------------------------------- Wahl
  async function choose(shot) {
    const post = shot && shot.post;
    if (!post || state.busy) { if (state.busy) toast({ title: titleEl.textContent, body: S.bvBusy, icon: "info", sound: false }); return; }
    state.busy = post.id;
    const bar = shot.querySelector(".bv-bar");
    bar.hidden = false;
    bar.querySelector(".progress").classList.add("is-busy");
    let r = null;
    try { r = await call("video.choose", { kind, id: post.id }); } catch (e) { r = { ok: false, message: e && e.message }; }
    state.busy = "";
    bar.hidden = true;
    if (closed) return;
    if (!r || r.ok === false) {
      sound.play("error");
      toast({ title: post.title, body: (r && r.message) || S.errorGeneric, icon: "warn", sound: false });
      return;
    }
    state.chosen = post.id;
    for (const s of grid.querySelectorAll(".bv-shot")) s.querySelector(".gal-mark").hidden = s.post.id !== post.id;
    sound.play("select");
    toast({ title: kind === "boot" ? S.bvTitleBoot : S.bvTitleSuspend, body: r.message || "", icon: "check", sound: false });
    if (router.top && router.top.inst === api) router.back();
  }

  function setSort(id) {
    if (!SORTS.includes(id) || id === state.sort) { sound.play("edge"); return; }
    state.sort = id;
    sound.play("tab");
    stopPreview();
    load(true);
  }

  grid.addEventListener("nav-focus", (e) => {
    for (const s of grid.querySelectorAll("[data-focus-default]")) s.removeAttribute("data-focus-default");
    e.target.setAttribute("data-focus-default", "");
    scrollTo(e.target);
    planPreview(e.target);
  });
  grid.addEventListener("nav-blur", () => stopPreview());
  grid.addEventListener("press", (e) => choose(e.target.closest(".bv-shot")));
  sortBtn.addEventListener("press", () => setSort(state.sort === "popular" ? "new" : "popular"));

  function onPad(button, ev) {
    if (ev.repeat) return false;
    switch (button) {
      case "l1": setSort("popular"); return true;
      case "r1": setSort("new"); return true;
      case "triangle": setSort(state.sort === "popular" ? "new" : "popular"); return true;
      default: return false;
    }
  }

  // Fortschritt des Ladens (Kern: video.progress)
  function onEvent(event, payload) {
    if (event !== "video.progress" || !payload || payload.kind !== kind || payload.id !== state.busy) return;
    const shot = [...grid.querySelectorAll(".bv-shot")].find((s) => s.post.id === payload.id);
    if (!shot) return;
    const total = Number(payload.total) || 0;
    const bar = shot.querySelector(".progress");
    bar.classList.toggle("is-busy", !total);
    bar.style.setProperty("--p", total ? Math.min(1, (Number(payload.done) || 0) / total) : 0);
  }

  const api = {
    el, onPad, onEvent,
    onShow() { nav.ensure(); },
    onHide() { stopPreview(); },
    destroy() { closed = true; serial += 1; stopPreview(); },
  };
  paintSub();
  load(true);
  // Test helper: what the selection currently shows
  window.__bootVideos = { get state() { return { ...state, posts: state.posts.length }; }, get preview() { return preview ? preview.shot.post.id : ""; } };
  return api;
}

export const screens = [{ id: "boot-videos", create }];
