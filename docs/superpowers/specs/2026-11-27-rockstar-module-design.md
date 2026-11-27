# Rockstar module (Vorbis 1.0) - design

Date: 2026-11-27 - Status: awaiting approval

## Intent and why
The Rockstar Games Launcher takes a long time to open, and that is the only slow part of starting a Rockstar game (GTA V Enhanced today). The
person's own observation: the launcher already signs in through Steam, so no login is needed. If the launcher is already running when the game
starts, the game opens straight away. So the module starts the launcher with the session, keeps it running hidden, and the person never sees it.

## Goals
* The launcher is up before a Rockstar game is started, so the game starts without waiting for it.
* The launcher's windows never show, neither at session start nor while a game starts.
* A page in Settings > Modules > Rockstar: "Start with the session" on/off, the Proton version, the state, nothing else.
* The same shape for the next modules (Ubisoft, Battle.net): a module = a state machine (off, starting, ready, error) plus a page.

## Non-goals
* No emulation of Rockstar's launcher or servers, no login handling by us: the real launcher does its own sign-in (decided: a "shim" here means an
  adapter in Vorbis, not a replacement of the launcher).
* No per-game launcher, no restarting the launcher for each game (the person ruled it out).
* Games that do not start through Aurelia (the `launcher=rockstar` entries of the local library) are not covered in this round.
* Ubisoft and Battle.net are later modules; only the shared shape is prepared.

## Anti-goals (a failure even if it works)
* The launcher window appearing during a game start, or the person having to open it.
* A Rockstar game that starts in another Wine session than the launcher (it would not find it).
* Costing memory and CPU when the module is off.

## Constraints (checked in the code, or marked as to check)
* Wine: a prefix's `wineserver` and every Wine client that talks to it must be the same Wine build. Two Proton versions cannot share one running
  prefix. So the module owns **one prefix and one Proton version**; every Rockstar game uses them. (From memory of how Wine works: confirmed by the first step below.)
* The prefix is resolved by Aurelia (`wineprefix_for_game` in `core/utils.rs`): per-game compat data, or one master prefix. There is no
  per-game prefix path yet, and the game's Proton comes from `--proton` / the config.
* The launcher must run through the same launch path as the game (the Steam shim, the runtime container, the environment), or it will not see the game.
* Gamescope: a window is hidden by tagging it with `HIDDEN_APPID` (`gs/focus.py`). That path expects a launcher that starts inside a game's app; a
  background launcher is an app of its own (E139 background apps, like Discord).
* The shim and the `play` flow (`--plus`) put their DLLs into the prefix that the game uses; a module prefix gets the same files.

## Approaches considered
* **A. Vorbis starts the launcher with umu/Proton by itself.** Quick, but Vorbis would have to guess prefix, Proton version and container. A different
  per-game Proton, or a changed prefix, puts launcher and game in different sessions. Rejected by the person for that reason.
* **B. Aurelia starts the launcher through the game's own launch path (chosen).** Aurelia already knows prefix, Proton and runtime; the launcher and the
  game join one Wine session. Costs Rust work (a new command and a prefix override).
* **C. A throwaway test first.** Not an approach but the first step of B (see "Order of work").
Chosen: B. The person's reason: the Proton version is a per-game option, and only Aurelia resolves it for real.

## Design
### Aurelia
1. **Prefix override per game.** `UserAppConfig` gets an optional prefix path (`steam_prefix_path`); `wineprefix_for_game` returns it when set.
   `aurelia config` (or the existing per-game config call) can set it. Proton stays the existing `--proton`/per-game value.
2. **`aurelia companion`**, for programs that live next to games:
   * `companion start --app <steam app id> --exe <path in the prefix> [--args ...]`: runs the program through the same pipeline as `play` for that
     app (same prefix, Proton, runtime container, Steam shim), but does not wait for it and does not count as the game. The persistent Aurelia
     daemon keeps it alive.
   * `companion stop <name>`, `companion status [--json]` (names, state, process).
   * Event lines on the `--json` stream: `{"event":"companion","name":"rockstar","state":"starting|ready|exited","error":...}`.
   "ready" is decided by Aurelia where it can be (launcher process up and its window mapped); otherwise by an explicit grace marker (see What is left).
3. `play` for a game whose config points to that prefix joins the already running Wine session (no second `wineserver`).
4. **Which games need a companion is detected, never listed by game.** Aurelia keeps a small catalog of *launchers* (a handful, stable: Rockstar, later
   Ubisoft Connect, EA, Battle.net), each with its publisher names, its program names and where its executable lives in a prefix. A game is matched in
   this order:
   1. **Publisher from the Steam product info** (`publishers` of the app, already read by `get_product_info`; GTA V Enhanced reports "Rockstar Games"):
      a case-insensitive match against the catalog's publisher names. Any future title of that publisher matches without a change.
   2. **Learned at the first launch:** if a program of a catalog launcher shows up in the game's process tree while it starts (the `LAUNCHER_PROGRAMS`
      idea, now data in the catalog), the game is recorded as using it (per-game config `companion: "<launcher>"`). This covers games whose publisher
      string is odd or a different publisher.
   3. **The game's page can force it:** `auto` (default) / `off` / a launcher; the person is never asked to maintain a list.
   `aurelia list --json` and `companion needs <app>` return the result (`"companion": "rockstar"` or `null`), so Vorbis asks Aurelia and keeps no list of games.

### Vorbis
1. **Module part `wiring_rockstar.py`** (pattern of `wiring_discord.py`): on session start, if the option is on, calls `aurelia companion start` for the
   Rockstar game's app id with the Rockstar Games Launcher path inside the module prefix. Tracks the state (off, starting, ready, error) from the events.
   If the launcher dies on its own it is started again once (then waits for the next session): no restart per game.
2. **Hidden.** The module's launcher is a background app with all its windows tagged hidden; there is no 60 s reveal timer. A single action in the module page
   ("Open launcher", off by default) reveals it for the cases that need a person, and nothing else does.
3. **The module's prefix** `~/Games/Aurelia/modules/rockstar`, created by the module on first start (new, as decided), with the launcher installed once
   from the game's own installer; **its Proton version** is a setting of the page.
4. **Rockstar games use it.** When the module is on, the Vorbis start path for any game that Aurelia reports with `companion: "rockstar"` passes the module
   prefix and Proton to Aurelia (config override + `--proton`). On the game's page the Proton and prefix options are shown as "managed by the Rockstar module" and are read-only.
5. **Page** in Modules (next to Aurelia): rows "Start with the session", "Proton version", state, "Open launcher", "Stop". Same Area pattern as
   `settings/modules.py`.
6. **Game start.** If the launcher is still starting, the start screen waits for "ready" (no timeout of its own, the launcher's state decides);
   if the module is off or errored, the game starts the old way.
7. **Session end / module off:** `companion stop`.

### States and errors
off -> starting -> ready; error (the launcher could not start: the note says why; the game start falls back to the old way); exited (the
launcher ended: one restart, then error). The page shows the state; a notification only on error.

## Order of work
1. **Step 0, throwaway test (no product code).** In a scratch prefix, start the Rockstar Launcher alone with the Steam environment, wait until it idles,
   then start GTA V Enhanced with `aurelia play` in the same prefix and Proton. Questions it answers: does the launcher reach a usable state with no
   game handing it the Steam login; does the game then see it and start straight away; do two Aurelia invocations share one Wine session.
2. If step 0 says yes: Aurelia (prefix override, `companion`), then the Vorbis module and page, then tests and install.
3. If the launcher only becomes usable when the game starts it (it needs the game's Steam handoff): the module keeps the launcher in its "pre-initialised"
   state (everything it does before the login step) - a smaller gain, decided with the person after seeing the numbers.

## What is left to the builder
* Where "ready" is read from (process and window, or a marker).
* The exact Aurelia flag names and the shape of the `companion status`/`needs` JSON, and the catalog's file format (data, not code, so a new launcher is an entry).
* The migration of settings if the prefix path changes later.
* Tests: unit tests for the state machine and the options; a fake `aurelia companion` for the Vorbis part; a real run on the machine for the rest.

## Risks
* The publisher match can miss a game (odd publisher string): the first-launch learning and the `auto/off/launcher` choice on the game's page cover it.
* **The biggest: step 0 may fail** (the launcher needs the game's handoff, or the sessions do not join). Nothing else is built before it is answered.
* The Rockstar launcher updates itself; an update during a session may restart it (state `exited`, one restart).
* A prefix created new needs the launcher installed once (a download of Rockstar's installer: asked before it happens).
* Anti-cheat (BattlEye on Enhanced) may object to a long-lived prefix process; seen only on a real run.

## Calls I made (marked as mine, not decided with the person)
* **Which games count as "Rockstar games":** detected by Aurelia, not listed (see Aurelia item 4): the publisher in the Steam product info, then what the first
  launch shows, with `auto/off` on the game's page. (Replaces my first idea of a list of app ids, which the person ruled out.) The catalog lists launchers, not games.
* **The "anchor" game:** `companion start` needs a game whose launch path gives the environment. The module uses the Rockstar game played last, else the first
  installed one; with none installed the module stays idle and says so.
* **One restart** of a launcher that exits by itself, then error until the next session.
* **No reveal timer:** the launcher is only shown by the "Open launcher" action.
* **Rockstar's installer is downloaded only after asking**, once, when the module prefix is created.
* **Page text and strings** follow the existing Modules page (English source, German in `de.json`).
