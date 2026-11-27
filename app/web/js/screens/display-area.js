// "Check display area" (Settings › Screen and video, result {ui: "display-area"}):
// four marks exactly in the corners of the picture and a frame at the picture edge. If they are not fully
// visible, the TV crops the picture (overscan). There is nothing to adjust here: the
// core has no value for it, the remedy lies with the TV.
import { h } from "../core/dom.js";
import { nav } from "../core/nav.js";
import { router } from "../core/router.js";
import { S, fmt } from "../core/strings.js";

function create() {
  const done = h("div.btn.area-done", { "data-focus": true, "data-focus-default": true }, h("span.btn-label", { text: S.areaDone }));
  done.addEventListener("press", () => router.back());
  const size = h("div.area-size");
  const el = h("div.area",
    h("div.area-frame"),
    ["tl", "tr", "bl", "br"].map((corner) => h("div.area-mark.is-" + corner)),
    h("div.area-box", { "data-bounds": true },
      h("div.area-title", { text: S.areaTitle }),
      h("div.area-text", { text: S.areaText }),
      h("div.area-text.is-second", { text: S.areaHelp }),
      size,
      done));

  function paintSize() {
    // real pixels, as Gamescope hands them to the TV
    const ratio = window.devicePixelRatio || 1;
    size.textContent = fmt(S.areaSize, { w: Math.round(innerWidth * ratio), h: Math.round(innerHeight * ratio) });
  }
  window.addEventListener("resize", paintSize);
  paintSize();

  return {
    el,
    onShow() { nav.ensure(); },
    destroy() { window.removeEventListener("resize", paintSize); },
  };
}

export default { id: "display-area", create };
