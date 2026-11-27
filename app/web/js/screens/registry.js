// Screens that live in a file of their own and export `screens = [...]` (E103): loaded one by one, a broken one is reported and skipped.
export async function loadModules(router, paths, report) {
  for (const path of paths) {
    try { const m = await import(path); router.register(...(m.screens || [])); }
    catch (e) { report("Bildschirme " + path + ": " + (e && e.stack || e)); }
  }
}
