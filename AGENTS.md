# corsair-icue macros

Dynamic, status-aware lighting for the 18 G-keys on a Corsair K95 RGB (original
model, G1–G18 in 6 rows × 3, numbered left→right per row). Example: press G10 →
VS Code builds → G10 breathes blue while building → green on success / red on failure.

## Architecture

```
G-key ─(iCUE SDK key event)→ daemon ─(sends Ctrl+Alt+Shift+Fn)→ VS Code keybinding
   └→ vscode-extension: gkeys.runTask {task, key}
         task events ─HTTP→ daemon (127.0.0.1:47800) ─iCUE SDK v4 (shared mode)→ G-key LED
```

- **No iCUE setup** beyond enabling the SDK. The daemon takes over presses of exactly the
  G-keys that have an action; iCUE keeps the rest, and all non-G-key lighting.
  alpha=0 hands a key's lighting back to the profile.
- `daemon/` – Python 3.14, `cuesdk` 4.0.84 (official ctypes binding, bundles the DLL).
  Owns per-key state and renders at 30 fps. Stdlib HTTP server, no other deps.
- `vscode-extension/` – TypeScript, no runtime deps. Translates task/debug
  lifecycle into `POST /led`. Packaged as a local `.vsix`.

### Daemon HTTP API
- `POST /led {"key": "G10"|10, "state": <state>, "color"?: [r,g,b]}`
- `POST /led {"key", "preview": [r,g,b]|null}` – show a color over the key's state without
  saving (editor's color chooser); expires after 10 s unless repeated
- `POST /arrange {"dry_run"?: bool}` – tidy windows (see below)
- `POST /reload` – re-read config.json (400 and keeps the old one if invalid)
- `POST /macro {"key"}` – run that key's action now
- `POST /quit` – shut down cleanly (`gkeys_daemon.py --stop`)
- `POST /clear`, `GET /state`, `GET /health`
- `/macro`, `/reload`, `/arrange`, `/quit` refuse requests with an `Origin` header (web pages).
- States: `idle` (iCUE shows through) · `running` (breathing) · `success`
  (solid, fades after `success_hold_s`) · `failed` (solid until next state;
  `failed_hold_s: 0`) · `active` (solid, e.g. debug session alive)
- All timing/colors in `daemon/config.json`.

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
  then `fill_order`) → split multi-zone windows → overlap: higher priority evicts the
  lowest-priority window (which stays put, behind), else stack behind same app /
  lowest priority → monitors with `spans` that changed re-flow (DELD070: 1 → maximized,
  2 → 2/3 + 1/3) with the fewest moves.
- Config: `config.json > arrange` (`ignore_monitors`, `fill_order`, `monitors.<model>.spans`, `rules`
  matching `process`/`class`/`title` → `priority`, `monitor`, `zones` (0-based), `ignore`).
  `slots`: monitor → layout id → zone (0-based, string) → program. That program's first windows
  always go to those zones (already there first, then same monitor, then most recent), even if
  visible elsewhere, and can't be evicted: VS Code → both halves of DEL4080. Keyed by layout id
  so switching FancyZones layouts keeps each layout's assignments.
  `ignore_monitors` (model ids) wins over `fill_order` and rules: nothing is moved
  onto those monitors, and windows already there are brought back. Monitors merely
  missing from `fill_order` are left alone entirely.
- Ignored: minimized, cloaked (other virtual desktops), tool/owned/non-resizable
  windows, borderless fullscreen, Firefox Picture-in-Picture.
- Voicemeeter (not resizable) is never moved and its area isn't reserved; overlap is accepted.
- Elevated windows can't be moved by a non-elevated daemon (logged, skipped).
- Always try `python arranger.py --list` / `--dry-run` first; they move nothing.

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
- The editor holds mutex `GKeyLightsEditor` so setup asks for it to be closed.
- A new lazy or dynamic import must still be visible to PyInstaller.

## Intended 18-key layout (from planning)

| Row | Keys | Global profile | VS Code profile | Color |
|---|---|---|---|---|
| 1 Layouts | G1–G3 | **Tidy windows** (`Ctrl+Alt+Shift+F12`) · FancyZones layouts 2–3 | same | blue |
| 2 Desktops | G4–G6 | Launch "Dev" PowerToys Workspace · desktop ← · → | same | cyan |
| 3 Tools | G7–G9 | Command Palette · Text Extractor · Color Picker | same | yellow |
| 4 Build/Run | G10–G12 | media prev/play/next | Build · Debug · Stop | green (stop orange) |
| 5 Git | G13–G15 | Snip · Clipboard history · Lock | stage all · commit · sync | purple |
| 6 Ship | G16–G18 | mute · vol− · vol+ | **Deploy** (red, far corner) · run tests · test at cursor | red/orange |

The VS Code column is each key's `apps` entry for `Code - Insiders.exe` (the VS Code used on
this machine; user dir `%APPDATA%/Code - Insiders/User`, CLI `code-insiders`). G2–G4 have no
action yet (no FancyZones layout hotkeys or PowerToys Workspace exist). Example bindings in `examples/`.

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

## Open questions – answer by running `daemon/spike_test.py`
1. ~~Does the original K95 RGB expose G1–G18 in the SDK's G-key LED group?~~ **Yes**, group 1, indices 1–18.
2. ~~Shared mode: does coloring only G10 leave other keys on the iCUE profile?~~ **Yes** (read-back).
3. ~~Does alpha=0 return a key to the profile color (vs. black)?~~ **Yes** (read-back).
4. ~~Do G-key presses arrive as `CEI_KeyEvent`?~~ **Yes**, confirmed with physical presses.

## Gotchas
- Compound tasks (`dependsOn`) have no process/exit code; extension infers
  failure from any child exiting non-zero. Prefer a single shell task
  (`npm run build && npm run deploy`).
- Background/watch tasks never end → would breathe forever. Don't bind them.
- F5 debugging isn't a task; tracked via debug session events (`active` → `idle`).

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
.venv\Scripts\python gkeys_daemon.py --demo # cycle all effects on G1..G18
python arranger.py --list | --dry-run       # inspect / plan window tidy (moves nothing)

scripts\run-daemon.cmd [-Console | -Stop]    # (re)start in background, logs to daemon/gkeys.log; sets up venv
scripts\install-extension.cmd [-Editor code] # build, package, install (default: Insiders)
scripts/run-gui.cmd                          # config editor
scripts\build-installer.cmd [-InstallInno | -SkipInstaller | -SkipTests]   # exe installer in dist/
cd daemon && python -m unittest test_gui_model test_volume test_autostart test_daemon
```
