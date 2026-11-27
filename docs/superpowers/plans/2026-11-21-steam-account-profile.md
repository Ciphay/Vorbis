# Steam account profile and sign-in Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connected accounts › Steam opens a profile page (avatar, totals, achievements ribbon, recent games, activity) with "Switch account", "Sign out", and a pad-only sign-in modal (QR, password, Steam Guard).

**Architecture:** A new core part `wiring_accounts` runs `aurelia --json login` as a managed child and streams its JSON events to a JS modal; a profile builder merges local data (Aurelia `user me`/`list`, Vorbis history, existing trophies) with an optional public-web enrichment; two new JS pieces (profile screen, login modal) reuse the existing trophies screens, dialogs and floating keyboard.

**Tech Stack:** Python 3 core (`app/couch`), GTK/WebKit page in plain JS (`app/web`), Aurelia 0.2.5 CLI driver mode, `qrcode-generator` (MIT) embedded.

**Spec:** `docs/superpowers/specs/2026-11-21-steam-account-profile-design.md`

## Global Constraints

- UI source language is English; every new visible text gets an entry in `app/couch/i18n/de.json` (core texts) or `app/web/js/core/strings-de.js` (page texts, same key as in `strings.js`).
- The password is only ever passed to the child through `AURELIA_PASSWORD` in its environment: never in argv, never logged, never stored.
- Aurelia is `aurelia_binary()` from `app/couch/launch/__init__.py`, environment from `aurelia_env()` (keeps `AURELIA_DISABLE_KEYRING=1`).
- Cancelling or failing a login never removes the current session; only "Sign out" does.
- Web enrichment: anonymous request to steamcommunity.com, public profiles only, silent on any error.
- "Switch account" and "Sign out" are disabled with a short message while a Steam game runs.
- Targeted quick checks only (no full test suites); build/restart the nested window with `/tmp/claude-1000/restart.sh`, never while a game runs.
- Reduce-motion and the skeleton pattern (`skelDelay`, `.skel-bar`, `.is-reveal`) apply to new loading states.

## Review Focus

- Login child dies or stdin closes mid-flow → modal shows a failed step, no zombie process, old session intact.
- Wrong password / wrong Guard code → error sentence from `result.type`, user can retry without reopening the modal.
- QR code rotates while the modal is open → the shown code always matches the latest `qr_challenge`.
- Profile with no history, private profile, or no network → page still complete from local data, no error toasts.
- Two quick presses on "Switch account" → only one login runs (second start is refused).

## File Structure

- Create `app/couch/accounts/__init__.py`, `steam_login.py` (login child driver), `steam_profile.py` (profile builder + web part).
- Create `app/couch/wiring_accounts.py` (RPC + events), modify `app/couch/wiring.py` (`PARTS`).
- Modify `app/couch/settings/accounts.py` (row opens the profile screen).
- Create `app/web/js/screens/steam-profile.js`, `app/web/js/components/steam-login.js`, `app/web/css/steam-profile.css`, vendor `app/web/js/vendor/qrcode.js`; modify `app/web/js/main.js` (register screen), strings and de.json.
- Tests: `app/tests/test_accounts_login.py`, `app/tests/test_accounts_profile.py` (run with `python3 -m unittest`).

---

### Task 1: Login child driver

**Files:**
- Create: `app/couch/accounts/__init__.py`, `app/couch/accounts/steam_login.py`
- Test: `app/tests/test_accounts_login.py`

**Interfaces:**
- Produces: `class SteamLogin(command: list[str], env: dict, on_event: Callable[[dict], None])` with `start(mode: str, username: str = "", password: str = "") -> bool` (mode `"qr"` or `"password"`; False if one is already running), `send(text: str) -> None` (a Guard code line), `cancel() -> None`, `running -> bool`. `on_event` receives dicts `{"step": "qr"|"scanned"|"waiting"|"guard"|"done"|"failed", "qr": url?, "guardType": "email"|"device"|"device_confirmation"?, "error": str?}`.

- [ ] **Step 1: Write failing tests** using a fake child (`python3 -c` script printing JSON lines) passed as `command`: `test_qr_challenge_becomes_qr_step`, `test_qr_rotation_emits_each_url`, `test_guard_required_device_confirmation_maps_guardType`, `test_send_writes_line_to_stdin`, `test_cancel_writes_cancel_and_ends`, `test_result_ok_emits_done`, `test_result_error_emits_failed_with_type`, `test_second_start_refused`, `test_password_only_in_env_not_argv` (assert the fake child's argv lacks the password and `AURELIA_PASSWORD` equals it), `test_child_exit_without_result_emits_failed`.
- [ ] **Step 2: Run** `cd app && python3 -m unittest tests.test_accounts_login -v` → FAIL (module missing).
- [ ] **Step 3: Implement** `steam_login.py`: spawn with `subprocess.Popen(command + ["--json", "login", ...], stdin=PIPE, stdout=PIPE, stderr=PIPE, env=env, text=True)`; QR mode `["--qr", "-t", "600"]`, password mode `["-u", username]`; a reader thread per stream parses JSON lines (events arrive on stderr and the final `result` on stdout; handle both); keep stdin open until the end; `cancel()` writes `cancel\n` then terminates after 3 s.
- [ ] **Step 4: Run** the same command → all PASS.
- [ ] **Step 5: Commit** `git add app/couch/accounts app/tests/test_accounts_login.py && git commit -m "feat: Steam login child driver"` (if the tree is not a git repo, skip the commit and note it).

### Task 2: Profile builder (local + web)

**Files:**
- Create: `app/couch/accounts/steam_profile.py`
- Test: `app/tests/test_accounts_profile.py`

**Interfaces:**
- Produces: `build_local(user_me: dict, games: list[dict], history: dict, trophy_summary: dict, trophy_items: Callable[[str], list[dict]]) -> dict` returning `{"signedIn": True, "steamId": int, "name": str, "avatar": str, "status": "online"|"offline"|"away"|"busy", "country": str, "since": int, "bio": str, "totals": {"games": int, "installed": int, "hours": int}, "recent": [{"id", "title", "hours", "last"}], "activity": [{"kind": "played"|"installed"|"unlocked", "title", "time"}], "ribbon": [{"icon", "name", "game", "time"}] (max 6)}`; `signed_out() -> {"signedIn": False}`; `parse_web(xml_text: str) -> dict` returning `{"level"?: int, "hours2w": {title: float}}` (empty dict on bad input); `fetch_web(steam_id: int, get: Callable[[str], str]) -> dict` (only when the profile is public; `{}` on any exception).
- Consumes: shapes of `aurelia --json user me`, `aurelia --json list`, `trophies.summary` and `trophies.game` as documented in `wiring_trophies.py`.

- [ ] **Step 1: Write failing tests**: `test_build_local_totals_from_games`, `test_ribbon_takes_newest_unlocked_across_games_max_six`, `test_empty_history_gives_empty_rows_not_error`, `test_status_mapping_persona_state` (0 offline, 1 online, 2 busy, 3 away), `test_parse_web_extracts_two_week_hours_and_level` (sample XML/HTML fixture in the test), `test_parse_web_bad_input_returns_empty`, `test_fetch_web_swallows_errors`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts_profile -v` → FAIL.
- [ ] **Step 3: Implement** the functions above (pure, no I/O except through the injected `get`); web source: the public community profile (`?xml=1`) for hours in 2 weeks and the profile page for level, parsed defensively.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git add ... && git commit -m "feat: Steam profile builder"`.

### Task 3: Core wiring (RPC and events)

**Files:**
- Create: `app/couch/wiring_accounts.py`
- Modify: `app/couch/wiring.py` (`PARTS`: add `"accounts"` before `"overlay"`)

**Interfaces:**
- Consumes: `SteamLogin` (Task 1), `build_local`/`signed_out`/`fetch_web` (Task 2), `aurelia_binary`, `aurelia_env`, existing `trophies.summary`/`trophies.game` handlers, `wiring._bg`, `app.rpc.register/emit`.
- Produces RPC: `accounts.steam.profile {}` → `signed_out()` or `build_local(...)`, then event `accounts.steam.profile.web {steamId, level?, hours2w}` when the web part arrives; `accounts.steam.login.start {mode, username?, password?}` → `{ok, message?}`; `accounts.steam.login.input {text}`; `accounts.steam.login.cancel {}`; `accounts.steam.logout {}` → `{ok, message?}`; `accounts.steam.canSwitch {}` → `{ok: bool, message?}` (false while a Steam game runs or Aurelia lacks driver support: `aurelia capabilities login --json` schema ≥ 2, message "This Aurelia version can't sign in from here. Update Aurelia."). Event `accounts.steam.login {step, qr?, guardType?, error?}`.

- [ ] **Step 1: Write failing test** `test_login_done_triggers_reconnect_and_refresh` with fakes for the runner and `SteamLogin`: on a `done` event the part calls `aurelia login --reconnect`, restarts the friends watcher, emits `library.changed`-style refresh (use the existing library refresh call), and emits `accounts.steam.profile.changed`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts_login -k reconnect -v` → FAIL.
- [ ] **Step 3: Implement** `extend(wiring)`; RPCs on worker threads via `wiring._bg`; logout = `aurelia logout` if the CLI has it, else remove Aurelia's `session.json` (find the path with the same helper `session-plain` uses), then reconnect and refresh; errors map to short English sentences (wrong password, wrong code, timed out, cancelled, no network) keyed by `result.type`.
- [ ] **Step 4: Run** the test → PASS; run `python3 -m compileall -q app/couch`.
- [ ] **Step 5: Commit** `git commit -m "feat: accounts wiring (profile, login, logout)"`.

### Task 4: Settings entry

**Files:**
- Modify: `app/couch/settings/accounts.py`

**Interfaces:**
- Consumes: settings action convention `{"ui": "<screen>"}` (see `settings/home.py:298`).
- Produces: row `accounts.steam` as an action row whose `action()` returns `{"ui": "steam-profile"}`; its value still shows the account name or "Not signed in".

- [ ] **Step 1: Write failing test** `test_steam_row_action_opens_profile_screen` (build the area with a fake `extra`, call `action("accounts.steam")`, assert `{"ui": "steam-profile"}`).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** (change `info` row to `action` row, keep hint). **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Steam row opens the profile screen"`.

### Task 5: Sign-in modal (page)

**Files:**
- Create: `app/web/js/components/steam-login.js`, `app/web/js/vendor/qrcode.js`
- Modify: `app/web/js/core/strings.js`, `app/web/js/core/strings-de.js`

**Interfaces:**
- Consumes: RPCs/events of Task 3; `dialog()`/`openLayer` from `components/dialog.js`, `askText({title, secret})` from `components/osk-input.js`, `confirm()`.
- Produces: `export async function openSteamLogin(): Promise<boolean>` (true when a sign-in finished). Steps rendered: choose (Scan QR code / Username and password) → qr (code drawn from the latest `qr` event; "Scanned – approve in the app") or password (username, then masked password via `askText`) → guard (`device_confirmation`: "Approve on your phone" waiting; `email`/`device`: code via `askText`) → done/failed. Circle goes back a step, or cancels while waiting.

- [ ] **Step 1: Add strings** (all step titles, hints, error sentences) to `strings.js` and German to `strings-de.js` with the same keys (prefix `acLogin…`).
- [ ] **Step 2: Vendor** `qrcode-generator` (MIT) into `app/web/js/vendor/qrcode.js` with its licence header; add a line to `THIRD-PARTY.md`.
- [ ] **Step 3: Implement** `openSteamLogin` as above; the QR is an inline SVG built from the library's module matrix; listen to `accounts.steam.login` events and remove the listener on close; call `accounts.steam.login.cancel` on any dismissal.
- [ ] **Step 4: Verify** `node --check app/web/js/components/steam-login.js` and, in the nested window, open the modal from the profile screen (Task 6) and run each way once; expected: QR shows and refreshes, wrong password shows the error sentence and allows retry, cancel leaves the account unchanged.
- [ ] **Step 5: Commit** `git commit -m "feat: Steam sign-in modal"`.

### Task 6: Profile screen

**Files:**
- Create: `app/web/js/screens/steam-profile.js`, `app/web/css/steam-profile.css`
- Modify: `app/web/js/main.js` (register `steam-profile` in the screen list), `app/web/index.html` (link the stylesheet), strings and de.json

**Interfaces:**
- Consumes: `accounts.steam.profile`, event `accounts.steam.profile.web`, `accounts.steam.canSwitch`, `accounts.steam.logout`, `openSteamLogin` (Task 5), existing `router.go("trophies")`, the `createRowList`/hub styles, `skelDelay`.
- Produces: screen id `steam-profile` (`export const screens = [{ id: "steam-profile", create }]`). Layout per spec: header (avatar, name, status dot, country · member since, bio), totals line, then focusable rows in order: achievements ribbon (press → `router.go("trophies")`), recent games, activity, "Switch account", "Sign out" (confirm → logout → page re-renders "Not signed in" with "Sign in"). Rows without data are hidden; all empty → one "Nothing played yet." line. Web data fades in with `.is-reveal` without moving layout.

- [ ] **Step 1: Strings and CSS** for the screen (reuse tokens; avatar circle, ribbon cards).
- [ ] **Step 2: Implement** the screen: skeleton placeholders first, then render the local profile, merge the web event when it arrives; disable "Switch account"/"Sign out" when `canSwitch` is false and show its `message` in a toast.
- [ ] **Step 3: Verify** `node --check` on the file; restart the nested window; open Settings › Connected accounts › Steam and check: profile renders, ribbon opens the trophies overview and a game opens its list, "Sign out" confirms and shows "Not signed in", "Sign in" opens the modal, a private/offline case still renders.
- [ ] **Step 4: Verify German** by starting with `LC_ALL=de_DE.UTF-8` (see `/tmp/claude-1000/restart-de.sh`) and checking the new texts are German.
- [ ] **Step 5: Commit** `git commit -m "feat: Steam profile screen"`.

---

## Self-review notes

- Spec coverage: profile page (T2, T3, T6), ribbon reuse (T6), three login ways + Guard (T1, T3, T5), switch/sign out semantics and game-running guard (T3, T6), version check (T3), empty states (T2, T6), web hybrid (T2, T3, T6), QR lib + licence (T5), i18n (T3, T5, T6).
- Names used across tasks: `SteamLogin`, `build_local`, `signed_out`, `fetch_web`, `accounts.steam.*` RPCs, event `accounts.steam.login`, screen id `steam-profile`, `openSteamLogin`.
