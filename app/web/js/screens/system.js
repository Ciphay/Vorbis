import { loadModules } from "./registry.js";

export async function registerSystemScreens(router, report) {
  const settings = await import("./settings.js");
  router.register(settings.settingsRoot, settings.settingsPage);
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
