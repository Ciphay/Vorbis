// The system screens: settings and everything it opens (archive installer, file picker, trash, images, explorer, backup ...).
// One list for both pages: the Home registers them next to its own screens, and the overlay's screen host (overlay/screens.js)
// registers them so they open over a running game without bringing the Home to the front.
import { loadModules } from "./registry.js";

export async function registerSystemScreens(router, report) {
  const settings = await import("./settings.js");
  router.register(settings.settingsRoot, settings.settingsPage);
  // an error in one of these must not keep the page from starting
  try {
    const [installer, files, trash, art, explorer, saves, textEditor] = await Promise.all([
      import("./installer.js"), import("./file-browser.js"), import("./trash.js"), import("./art-picker.js"),
      import("./explorer.js"), import("./saves.js"), import("./text-editor.js"),
    ]);
    router.register(...installer.screens, files.default, trash.default, ...art.screens, explorer.default, explorer.trashScreen, saves.default, textEditor.default);
  } catch (e) {
    report("Bildschirme des Installers: " + (e && e.stack || e));
  }
  await loadModules(router, ["./setup.js", "./osinstall.js", "./stats.js", "./backup.js", "./cleanup.js", "./gallery.js", "./storage-games.js", "./steam-profile.js"], report);
}
