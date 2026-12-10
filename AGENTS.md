# corsair-icue macros

Dynamic, status-aware lighting for the 18 G-keys on a Corsair K95 RGB (original
model, G1–G18 in 6 rows × 3, numbered left→right per row). Example: press G10 →
VS Code builds → G10 breathes blue while building → green on success / red on failure.

## Architecture

```
G-key ─(iCUE SDK key event)→ daemon ─(sends Ctrl+Alt+Shift+Fn)→ VS Code keybinding
   └→ vscode-extension: gkeys.press {key} → action → steps (tasks, debug sessions)
         status ─HTTP→ daemon (127.0.0.1:47800) ─iCUE SDK v4 (shared mode)→ G-key LED
```

- **No iCUE setup** beyond enabling the SDK. The daemon takes over presses of exactly the
  G-keys that have an action; iCUE keeps the rest, and all non-G-key lighting.
  alpha=0 hands a key's lighting back to the profile.
- `daemon/` – Python 3.14, `cuesdk` 4.0.84 (official ctypes binding, bundles the DLL).
  Owns per-key state and renders at 30 fps. Stdlib HTTP server, no other deps.
- `vscode-extension/` – TypeScript, no runtime deps. Runs per-project actions and
  translates task/debug lifecycle into `POST /led`. Packaged as a local `.vsix`.

### Daemon HTTP API
- `POST /led {"key": "G10"|10, "state": <state>, "color"?: [r,g,b]}`
- `POST /led {"key", "preview": [r,g,b]|null}` – show a color over the key's state without
  saving (editor's color chooser); expires after 10 s unless repeated
- `POST /context {"id", "app", "keys": {"G10": bool}, "focused"?, "gained"?}` – a window's
  report; `"keys": null` forgets the window and its states.
  `GET /context` → foreground program, front window, windows, dark keys
- `POST /led` with `"window": id` sets a state that shows only while that window is in front
- `POST /arrange {"dry_run"?, "preset"?, "cycle"?, "keep_active_on_top"?}` – tidy windows (see below)
- `POST /displays/restore {"dry_run"?}` – windows back to this monitor setup's snapshot;
  `GET /memory` – learned places, usage, saved setups
- `POST /reload` – re-read config.json (400 and keeps the old one if invalid)
- `POST /macro {"key"}` – run that key's action now
- `POST /quit` – shut down cleanly (`gkeys_daemon.py --stop`)
- `POST /restart` – run the code on disk with `--check` (500 and keep running if it fails), then
  stop and start a copy with the same arguments + `--replace --no-elevate`. The copy is a child,
  so it keeps the admin rights without a UAC prompt. `gkeys_daemon.py --restart` waits for the
  new pid in `/health`; this repo's G11 (`.vscode/`) is build + that + `gui.py --replace`.
- `POST /clear`, `GET /state`, `GET /health`
- `/macro`, `/reload`, `/arrange`, `/quit`, `/restart` refuse requests with an `Origin` header (web pages).
- States: `idle` (iCUE shows through) · `running` (breathing) · `success`
  (solid, fades after `success_hold_s`) · `failed` (solid until next state;
  `failed_hold_s: 0`) · `active` (solid, e.g. debug session alive)
- All timing/colors in `daemon/config.json`.

### Windows and dark keys
- What a key shows: preview > the front window's state > the state without a window > resting.
- The front window is found by its handle (root owner), which the daemon binds to a report
  id when that report says `focused` and the program in front matches `app`. `gained` (the
  moment of focus) may take over a handle; a repeat may only claim an unbound one, because it
  can arrive just after a switch. A handle nobody claimed borrows nothing from other windows.
- A window state's clock starts when first rendered, so an unseen success doesn't fade away.
- A key with nothing to do shows (0, 0, 0) instead of its resting color. Unusable = the front
  window says false; without a report for that key, if it has `keys.<G>.needs_report` (G9–G12),
  or it has only `apps` actions (no `action`) and another program is in front. So a window
  running an old extension (installing does not reload open windows) shows those keys off.

### Keys: resting colors and macros (`config.json > keys`, `daemon/macros.py`)
- Per key, all optional: `label`, `color` (resting color; missing = iCUE profile color),
  `action` (`none`, `arrange`, `snap` + `direction`, `keys`, `open`, `run`), `apps` (process name → action, used
  when that program is in the foreground), `trigger` (optional extra global hotkey).
- Presses need `CAL_ExclusiveKeyEventsListening` (lighting stays shared); with less,
  `configure_key_event` returns `CE_InvalidOperation`. `is_intercepted=True` stops iCUE's own
  action. If refused, the daemon falls back to triggers only (`/health` → `macro_keys`).
- `macros.validate_config()` is the one authority on validity (daemon start, reload, GUI).
- `snap` only types Win+arrow, so FancyZones itself moves the window and keeps track of it
  (this machine: override Windows Snap on, move by position on, not across monitors).
- `snap` up (`arranger.snap_up`) cycles: a zone above → Win+Up; already in the top zone →
  maximize; maximized → the bottom zone under its restored position (moved by us, but learned).
- `/reload` reconfigures the volume wheel only if its section changed (reopening the port
  forgets GLM's level, and the editor reloads after every edit).
- Keep resting colors distinct from the status colors (G10/G11/G16 are dimmed for that).

### SDK facts (verified against cuesdk 4.0.84 source)
- LED id = `(group << 16) | index`; G-keys are group `CLG_KeyboardGKeys = 1`, index = G number.
- Enum class attributes are plain ints; enum *instances* (from callbacks) have `.value`.
- **Wrapper bug:** `CueSdk.disconnect()` / `unsubscribe_from_events()` drop the
  ctypes callback before calling the DLL → 0xC000001D crash. Keep a local
  reference to `sdk.session_state_changed_event_handler` / `sdk.event_handler`
  across those calls (done in `Lights.stop()` and `spike_test.py`).
- SDK callbacks run on a foreign thread: only record state there; do SDK work in the render loop.
- **Sleep/resume:** the session drops (`CSS_ConnectionLost`) and reconnects on its own, but
  `CorsairGetDevices` right after the reconnect can block for hours (seen 2026-12-02). Ending
  the session releases it (`CE_NotConnected`). The render-loop watchdog (`Lights._watchdog`)
  logs every thread's stack after `STALL_S` of no frames, then disconnects and reconnects.
- **Only once:** a disconnect races the call stuck inside the DLL. On 2026-12-08 (no sleep) a
  `set_led_colors` hung, every new session then hung in `get_devices`, and the 13th disconnect
  corrupted the heap (`0xc0000374`, process gone, nothing logged). So if the loop is stuck
  again within `SETTLE_S` of the reconnect, `Lights.wedged` is set (no more disconnects, not
  even in `stop()`) and `App.restart_after_stall` starts a successor as `/restart` does, then
  `os._exit`. At most `STALL_RESTARTS_MAX` per hour (env `GKEYS_STALL_RESTARTS`, inherited);
  beyond that the daemon stays up unlit.
  Right after iCUE starts, `get_devices` returns no devices; init retries every `INIT_RETRY_S`.
- Uncaught thread exceptions are logged via `threading.excepthook` (pythonw has no stderr).

## VS Code actions (`vscode-extension/src`)

- `gkeys.keys` (key → action name; default G7 `stageAndMessage`, G8 `commitAndPush`,
  G9 `install`, G10 `build`, G11 `run`, G12 `installer`; `debug` has no key; other names run the task of that name) and `gkeys.actions` (name → step or list of steps: `task`, `run`,
  `debug`, `command`, `action`). Both are merged entry by entry across user and
  project settings (`Project.setting`, not VS Code's own merge).
- `actions.ts` resolves a name: settings, else the remembered pick (workspace state),
  else tasks.json / launch.json, else a quick pick. Automatic `run`/`debug` prepend
  `build` unless the launch configuration has a `preLaunchTask` or no build is known
  without asking. Explicit definitions get nothing prepended.
- Without asking (automatic choice, lit keys), only `Project.ownTasks()` count: tasks.json, and
  detected tasks except types offered in any folder (`NEEDS_FILES`: `cmake` without
  CMakeLists.txt / presets / `cmake.sourceDirectory`, `cppbuild`). `fetchTasks` activates
  CMake Tools in every window. The quick pick still lists every task.
- `runner.ts` runs steps until one fails; pressing a key again stops its run. Job
  steps show `running`, program steps (`run`, `debug`, `keepsRunning` tasks) `active`.
  A program that ends normally or is stopped goes `idle`, not `success`.
- Keys, keybindings (`gkeys.press {key}`) and the daemon's combos are fixed per key;
  projects change only what the action means.
- `daemon.ts` sends one key's states in order and clears them when the window closes.
- `availability.ts` reports (`POST /context`) which of `gkeys.keys` have something to do
  (`Planner.available`, never asks; only the project's own setup counts, not the F5
  fallback): every window, on change, on gaining focus, and every
  10 s for a restarted daemon (which forgets states until they next change). Tasks are
  detected again only when project files or settings change.
- Every `/led` carries the window's id; closing the window withdraws it.
- When adding new extension features or key conventions that affect workspace setup or key
  assignments, also update `examples/agent-prompt.md` (and `examples/` / `README.md`).

## Volume wheel (`daemon/volume.py`, `config.json > volume_wheel`)

Volume up/down keys are swallowed by a low-level keyboard hook and sent to port "GLM Dynamic EQ" for
Genelec GLM as absolute volume: CC 20, channel 1, 27 = -100 dB ... 127 = 0 dB (dB = value - 127), 1 dB per
notch. GLM's real level is re-read when the wheel starts turning (CC 20 feedback, GLM-Control's log via
`level_log`); unknown → starts at `min`. `mode: relative` (`up_cc`/`down_cc`, GLM: 21/22) also exists.
As of 2026-11-30 GLM showed our messages in its log but did not act on CC 20/21/22.
Keys our own macros send are tagged (`macros.OWN_KEYS`) and still change Windows volume.
Port missing → keys pass through to Windows. The hook must stay fast: it only queues.
`/health` → `volume_wheel`: port open.

## Window arranger (`daemon/arranger.py`)

G1's macro (`keys.G1`, trigger `Ctrl+Alt+Shift+F12`, action `arrange`) tidies
the whole desktop: **every window visible, moving as few as possible.**

- Zone geometry comes from FancyZones' own files (`%LOCALAPPDATA%\Microsoft\PowerToys\FancyZones`:
  `applied-layouts.json` + `custom-layouts.json`), matched per monitor by model +
  instance id from `EnumDisplayDevices` (monitor *numbers* in those files are stale).
  Windows are moved with `SetWindowPos`, not via FancyZones (it has no API), so
  FancyZones doesn't consider them "zoned".
- Algorithm: settled windows (filling a zone / adjacent-zone block / maximized,
  not covered) and fully visible unzoned windows (`visible_threshold`, default 0.97)
  that don't cover a settled one stay → others by priority take free zones (rule's preferred monitor,
  then `fill_order`) → split multi-zone windows → overlap: spread evenly over low slots and Any
  tiles (low first when equally full; the first window covers a low slot's program, later ones
  go behind that window), else higher priority evicts the lowest-priority window (which stays put,
  behind), else stack behind same app / lowest priority → monitors with `spans` that changed
  re-flow (DELD070: 1 → maximized, 2 → 2/3 + 1/3) with the fewest moves.
- Repeat press: the same arrange key again within `arrange.cycle_window_s` (default 15 s; another
  macro or a reload ends the streak) plans as usual, then each program's windows trade places
  (`rotate_programs`: places ordered by monitor, zones, front to back; each window takes the
  next place), so hidden ones come forward in turn. Other programs stay. The first press only tidies.
  If the active window ends up behind, the focus goes to its program's window that took its place.
  An arrange action's `keep_active_on_top: true` (editor switch "Keep active window on top")
  keeps the active window out of the rotation: it stays in front in its planned place.
- The active window is never planned behind another: on its full monitor it covers a low slot,
  else the least important window, else the nearest slot; nothing evicts it. Restoring or
  maximizing activates a window, so `arrange()` gives the focus back afterwards.
- Config: `config.json > arrange` (`ignore_monitors`, `fill_order`, `monitors.<model>.spans`, `rules`
  matching `process`/`class`/`title` → `priority`, `monitor`, `zones` (0-based), `ignore`).
  `slots`: monitor → layout id → zone (0-based, string) → program, or
  `{"program", "priority": "low"}` (plain string = normal; `macros.slot_entry` / `arranger.slot_entry`
  read both). That program's first windows always go to those zones (already there first, then
  same monitor, then most recent; normal slots before low ones), even if visible elsewhere, and
  can't be evicted: VS Code → both halves of DEL4080. A low slot's window may be covered by a
  window that found no free zone. Keyed by layout id
  so switching FancyZones layouts keeps each layout's assignments.
  `ignore_monitors` (model ids) wins over `fill_order` and rules: nothing is moved
  onto those monitors, and windows already there are brought back. Monitors merely
  missing from `fill_order` are left alone entirely.
- Ignored: minimized, cloaked (other virtual desktops), tool/owned/non-resizable
  windows, borderless fullscreen, Firefox Picture-in-Picture.
- Voicemeeter (not resizable) is never moved and its area isn't reserved; overlap is accepted.
- Elevated windows can't be moved by a non-elevated daemon (logged, skipped).
- Always try `python arranger.py --list` / `--dry-run` first; they move nothing.

### Between presses (`window_events.py`, `window_memory.py`, `display_restore.py`)
Switches under `arrange`, all default `true`: `learn`, `place_new`, `restore_displays`.
- `window_events.WindowEvents`: WinEvent hooks (foreground, show, destroy, location change) on
  their own thread; the callback only queues. A worker reports focus, moves that settled for
  0.8 s (not within 3 s of the window opening), windows never seen before 1 s after they show,
  and closed ones. Callbacks run one at a time on that worker.
- `window_memory.WindowMemory` (`window-memory.json` next to the config): seconds in front per
  window (half-life 15 min), each window's home (last zone block, by the user or a tidy), and
  learned places per program + monitor + layout id (only the user's moves; half-life 7 days,
  counts from score 1.5, i.e. two recent placements). `annotate()` fills `Win.usage/home/learned`.
- Planner: `pick` tries home, rule zones, learned blocks (whole block if free, else one free zone
  of it), then the nearest zone; `order` = active's monitor, home, rule monitors, learned, fill.
  Unsettled windows go busiest first within a priority, a slot goes to its program's busiest
  window, and `outranks()` lets a window ≥ 60 s and 2× busier cover one of the same priority.
- Learning (`App._on_moved`): only the front window, not moved by us (`arranger.OWN_MOVES`, set
  by `move_window` and the restore), and only while `displays.stable()` (no monitor change for 10 s).
- New windows (`arranger.plan_new` / `place_new`): nobody else moves. Already alone in a zone
  block of its own, or maximized → left. Else its program's free slot, rule zones, learned
  blocks, a free zone (own monitor, rule monitors, `fill_order`; other programs' slots last;
  an empty monitor with `spans["1"]` gets that), else covers a zone on its own monitor (low slot,
  Any tile, nearest). Uses the preset of the last tidy. Skipped while a tidy runs.
- `display_restore.DisplayRestore` (`displays.json`): polls the monitor setup every 2 s. Once a
  setup has been stable 10 s, every 5 s it saves where each window is; when a known setup comes
  back (settled 3 s) it moves windows back, except those the user moved since and reused
  handles. Not on the daemon's first look (a restart). Snapshots are tied to the logon session.

Monitors here: DEL4080 (left) and SAM0BC9 (primary) – "Horizontal 2" (two halves);
DELD070 – vertical 1440×2560, "Vertical 3"; ACI28A3 – ASUS 4K, 7 zones (last resort);
PHL01EA – Philips TV, usually off, ignored.

## GUI (`daemon/gui*.py`)

PySide6 (Qt Widgets; replaced tkinter, which was laggy). All non-Qt logic is in `gui_model.py`.
`gui.py` window and behaviour · `gui_widgets.py` theme (Fusion + style sheet from `gm.PALETTES`) and
painted widgets · `gui_dialogs.py` real and stub dialogs · `gui_smoke.py` smoke test. Edits
`config.json` (atomic save, `.bak`, keeps unknown fields), then `POST /reload`. Tabs: key, status
effects, window layout (`arrange.slots`). Dark mode by default, stored in
`%LOCALAPPDATA%/gkeys-gui/settings.json`.
- Autosave: every edit goes through `after_edit()`, which saves after a 600 ms pause; there is no
  Save button. Invalid configs are never written. Undo is a history of saved states in
  `gm.ConfigDoc`. A clean editor rereads the file when it changes on disk; a dirty one asks.
- Color chooser: nothing is saved while it is open; the key follows via `/led` preview, which ends
  only after the daemon has reloaded the new color.
- Dragging a key tile onto another swaps their entries (and `arrange.led_key`).
- Window layout: dragging a tile that has a program onto another editable tile (any monitor) swaps
  their slot entries, program and priority (`ConfigDoc.move_slot`); Ctrl copies, Esc cancels. When
  zoomed in, left-drag from such a tile moves it; from anywhere else (or middle button) it pans.
- Tests must not show windows or take focus: `python -m unittest test_gui_model` and
  `gui.py --smoke --config <temp copy>`. Never run them against the real config. (The smoke
  test copies the given file itself and uses a stand-in daemon.) For screenshots,
  set `Qt.WA_DontShowOnScreen`, `show()`, then `grab()`.
- Destroy the window (`gui.dispose`) before the interpreter exits: without it about one run in four
  crashed with an access violation.
- Don't give a `QWidget` subclass attributes that shadow Qt methods (`move`, `result`, `style`...).
- Large unused Qt files are filtered out of the build in `installer/gkeys.spec`.

## Installer and Start with Windows

`scripts/build-installer.cmd` → tests, `.vsix`, PyInstaller (`installer/gkeys.spec`, own venv in
`build/`), checks of the frozen exes, then Inno Setup (`installer/setup.iss`) →
`dist/gkeys-lights-setup-<VERSION>.exe`. Per-user install in `%LOCALAPPDATA%\Programs\G-Key Lights`.

- `daemon/app_paths.py` is the only place that knows source vs. frozen. Frozen: config in
  `%APPDATA%\G-Key Lights` (seeded once from the bundled `daemon/config.json`), log in
  `%LOCALAPPDATA%\G-Key Lights`. Don't build paths from `__file__` for user files.
- Both exes are windowed: `sys.stdout`/`stderr` are `None`.
- Autostart = `HKCU\...\Run` value `GKeyLights` (`daemon/autostart.py`; also reads Task Manager's
  `StartupApproved` flag). The editor checkbox and installer task (`--autostart on|off`) both use
  it; it is not stored in `config.json`. Key names are repeated in `setup.iss`.
- One daemon per port: `Server` disables `SO_REUSEADDR`. `--replace` stops the running one first.
- Setup and uninstall close what runs (`CloseRunning` in `setup.iss`): daemon `--stop` (HTTP, works on
  an elevated daemon), editors via plain `taskkill` (WM_CLOSE: they save), `taskkill /F` for the rest,
  and only if something still runs (elevated) a dialog with a UAC shield button → `runas taskkill /F`.
  No `AppMutex`: it only told the user to close the editor (the editor still holds `GKeyLightsEditor`).
- Installer tasks: `autostart`, `startmenu` (on), `desktopicon` (off). Both shortcuts run
  `gkeys-daemon.exe --open-editor` (`open_app`: start the daemon unless `/health` answers, then
  `launcher.open_editor`). 0.1's Start menu folder is deleted on upgrade.
- Icon: `daemon/assets/gkeys.ico`, drawn by `installer/make_icon.py` (checked in; rerun only to
  change the art). Embedded in both exes, bundled as data for `app_paths.asset_path`.

### Notification area icon (`daemon/tray.py`)
- The daemon shows it (`App.start_tray`, not with `--no-tray`): plain Win32 on thread `tray` with a
  hidden top-level window (message-only windows miss `TaskbarCreated`, sent when Explorer restarts).
  NOTIFYICON_VERSION_4: click = `NIN_SELECT`, right click = `WM_CONTEXTMENU`.
- Elevated daemon: `ChangeWindowMessageFilterEx` lets Explorer's messages through.
- Click / Open editor → `launcher.open_editor`: focuses the editor of this config (window property
  `instance_mark`), else starts one; an elevated caller starts it with Explorer's token
  (`run_as_shell_user`), so the editor isn't elevated. Ignores a second click within 3 s.
- Restart daemon = `/restart` (refused with a message box if the new code fails `--check`);
  Quit = `server.shutdown()`. Commands run on their own thread: they stop the tray thread.
- The tooltip shows the keyboard connection, refreshed every 4 s.
- Each editor marks its window (`SetPropW`, `gui.instance_mark(config)`). `gui.py --replace` sends
  `WM_CLOSE` to the editors of the same config (they save, as when closed by hand), waits up to
  15 s, and opens nothing if one stays open (it asked about a change it can't save).
- A new lazy or dynamic import must still be visible to PyInstaller.

## Intended 18-key layout (from planning)

As configured in `daemon/config.json`, which is the authority:

| Keys | Everywhere | In VS Code |
|---|---|---|
| G1–G3 | tidy windows: presets Vibecoding · Web · Tidal | same |
| G4–G6 | unused (dark) | Explorer · Search (toggle sidepanel, `Ctrl+Alt+Shift+F4`, `F11`) · unused |
| G7–G8 | – | stage all + AI commit message (opens Source Control) · commit + push across repo & submodules (`Ctrl+Alt+Shift+F9`, `F10`) |
| G9–G12 | – | build & install · build · build & run · build installer (`Ctrl+Alt+Shift+F7`, `F5`, `F6`, `F8`) |
| G13–G15 | Command Palette · Text Extractor · Color Picker | same |
| G16–G18 | snap left · up · right | git stage all · commit · sync (`Ctrl+Alt+Shift+F1`–`F3`) |

The VS Code column is each key's `apps` entry for `Code - Insiders.exe` (the VS Code used on
this machine; user dir `%APPDATA%/Code - Insiders/User`, CLI `code-insiders`). Example
bindings in `examples/`.

## Status

- [x] Daemon: HTTP API, state machine, breathing/fade, reconnect-on-session-change. Smoke-tested without hardware.
- [x] Extension: compiles, packages (`gkeys-lights-0.1.0.vsix`).
- [x] Arranger: planner tested on synthetic scenarios; `--list`/`--dry-run` verified on the real desktop.
- [x] Real move off the TV (250 % → 100 % DPI, normal and maximized) tested with a throwaway window: within 4 px.
- [x] Full tidy run on the real desktop via G1's macro (2026-11-30).
- [x] Real hardware (2026-11-30): daemon connects to the K95 RGB, gets shared control, accepts LED writes without SDK errors. Extension installed in VS Code Insiders.
- [x] LED read-back from iCUE: all 18 resting colors, failed, breathing and clear are correct.
- [x] Macros: hotkey → action, reload and failure handling tested.
- [x] Direct G-key presses confirmed on the real keyboard (G1, G5, G6).
- [x] Per-project build/run/debug actions (extension 0.2.0): checked against a stand-in
  `vscode` module (2026-12-01).
- [ ] Per-project actions tried in real VS Code with the keyboard.
- [x] Per-window keys and dark keys: daemon unit tests, the stand-in `vscode` module, and two
  such windows against the daemon's HTTP API (2026-12-01).
- [ ] Switching between two real VS Code windows seen on the keyboard.

## Open questions – answer by running `daemon/spike_test.py`
1. ~~Does the original K95 RGB expose G1–G18 in the SDK's G-key LED group?~~ **Yes**, group 1, indices 1–18.
2. ~~Shared mode: does coloring only G10 leave other keys on the iCUE profile?~~ **Yes** (read-back).
3. ~~Does alpha=0 return a key to the profile color (vs. black)?~~ **Yes** (read-back).
4. ~~Do G-key presses arrive as `CEI_KeyEvent`?~~ **Yes**, confirmed with physical presses.

## Gotchas
- Compound tasks (`dependsOn`) have no process/exit code; extension infers
  failure from any child exiting non-zero. Prefer a single shell task
  (`npm run build && npm run deploy`).
- Background/watch tasks never end → a build step would breathe until pressed again.
  A server or app belongs in a `run` action (`keepsRunning`).
- Exit codes of launched programs come from the debug adapter (a tracker watches for
  `exited`); without one a crash looks like a normal end. A `terminate`/`disconnect`
  before that means the user stopped it.
- Some debuggers rename their session, so a launch adopts unclaimed sessions.
- Plain F5 (no G-key) only lights a key if `gkeys.debugKey` is set.

## Roadmap ideas
- Git row: commit key lit only when the repo is dirty, sync key when behind remote.
- Deploy key mirrors GitHub Actions status (poll `gh run list`).
- Mic-mute key red while muted; Pomodoro progress across rows.

## Commands
```
cd daemon
python -m venv .venv && .venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python spike_test.py          # hardware checks
.venv\Scripts\python gkeys_daemon.py -v     # run in console
.venv\Scripts\python gkeys_daemon.py --restart  # running daemon restarts on new code, keeps admin
.venv\Scripts\python gkeys_daemon.py --demo # cycle all effects on G1..G18
python arranger.py --list | --dry-run       # inspect / plan window tidy (moves nothing)

scripts\run-daemon.cmd [-Console | -Stop]    # (re)start in background, logs to daemon/gkeys.log; sets up venv
scripts\install-extension.cmd [-Editor code] # build, package, install (default: Insiders;
                                             # the G9 task passes -ExecPath ${execPath}: the running build)
scripts/run-gui.cmd [--replace]              # config editor (--replace: close the open one first)
scripts\build-installer.cmd [-InstallInno | -SkipInstaller | -SkipTests]   # exe installer in dist/
cd daemon && python -m unittest test_gui_model test_volume test_autostart test_daemon
```
