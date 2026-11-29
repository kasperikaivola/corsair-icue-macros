# corsair-icue macros

Dynamic, status-aware lighting for the 18 G-keys on a Corsair K95 RGB (original
model, G1–G18 in 6 rows × 3, numbered left→right per row). Example: press G10 →
VS Code builds → G10 breathes blue while building → green on success / red on failure.

## Architecture

```
G-key ─(iCUE keystroke action)→ Ctrl+Alt+Shift+Fn ─→ VS Code keybinding
   └→ vscode-extension: gkeys.runTask {task, key}
         task events ─HTTP→ daemon (127.0.0.1:47800) ─iCUE SDK v4 (shared mode)→ G-key LED
```

- **iCUE stays in charge** of key bindings and base lighting. The daemon only
  overrides the G-keys it has state for; alpha=0 hands a key back to the profile.
- `daemon/` – Python 3.14, `cuesdk` 4.0.84 (official ctypes binding, bundles the DLL).
  Owns per-key state and renders at 30 fps. Stdlib HTTP server, no other deps.
- `vscode-extension/` – TypeScript, no runtime deps. Translates task/debug
  lifecycle into `POST /led`. Packaged as a local `.vsix`.

### Daemon HTTP API
- `POST /led {"key": "G10"|10, "state": <state>, "color"?: [r,g,b]}`
- `POST /arrange {"dry_run"?: bool}` – tidy windows (see below)
- `POST /clear`, `GET /state`, `GET /health`
- States: `idle` (iCUE shows through) · `running` (breathing) · `success`
  (solid, fades after `success_hold_s`) · `failed` (solid until next state;
  `failed_hold_s: 0`) · `active` (solid, e.g. debug session alive)
- All timing/colors in `daemon/config.json`.

### SDK facts (verified against cuesdk 4.0.84 source)
- LED id = `(group << 16) | index`; G-keys are group `CLG_KeyboardGKeys = 1`, index = G number.
- Enum class attributes are plain ints; enum *instances* (from callbacks) have `.value`.
- **Wrapper bug:** `CueSdk.disconnect()` / `unsubscribe_from_events()` drop the
  ctypes callback before calling the DLL → 0xC000001D crash. Keep a local
  reference to `sdk.session_state_changed_event_handler` / `sdk.event_handler`
  across those calls (done in `Lights.stop()` and `spike_test.py`).
- SDK callbacks run on a foreign thread: only record state there; do SDK work in the render loop.

## Window arranger (`daemon/arranger.py`)

One shortcut (`arrange.hotkey`, default `Ctrl+Alt+Shift+F12`, meant for G1) tidies
the whole desktop: **every window visible, moving as few as possible.**

- Zone geometry comes from FancyZones' own files (`%LOCALAPPDATA%\Microsoft\PowerToys\FancyZones`:
  `applied-layouts.json` + `custom-layouts.json`), matched per monitor by model +
  instance id from `EnumDisplayDevices` (monitor *numbers* in those files are stale).
  Windows are moved with `SetWindowPos`, not via FancyZones (it has no API), so
  FancyZones doesn't consider them "zoned".
- Algorithm: settled windows (filling a zone / adjacent-zone block / maximized,
  not covered) stay → others by priority take free zones (rule's preferred monitor,
  then `fill_order`) → split multi-zone windows → overlap: higher priority evicts the
  lowest-priority window (which stays put, behind), else stack behind same app /
  lowest priority → monitors with `spans` re-flow (DELD070: 1 → maximized,
  2 → 2/3 + 1/3) with the fewest moves.
- Config: `config.json > arrange` (`fill_order`, `monitors.<model>.spans`, `rules`
  matching `process`/`class`/`title` → `priority`, `monitor`, `zones`, `ignore`).
  Monitors not in `fill_order` (PHL01EA) and their windows are left alone.
- Ignored: minimized, cloaked (other virtual desktops), tool/owned/non-resizable
  windows, borderless fullscreen, Firefox Picture-in-Picture.
- Elevated windows can't be moved by a non-elevated daemon (logged, skipped).
- Always try `python arranger.py --list` / `--dry-run` first; they move nothing.

Monitors here: DEL4080 (left) and SAM0BC9 (primary) – "Inverse Priority Grid" 3 cols;
DELD070 – vertical 1440×2560, "Vertical 3"; ACI28A3 – 4K, 7 zones (last resort).

## Intended 18-key layout (from planning)

| Row | Keys | Global profile | VS Code profile | Color |
|---|---|---|---|---|
| 1 Layouts | G1–G3 | **Tidy windows** (`Ctrl+Alt+Shift+F12`) · FancyZones layouts 2–3 | same | blue |
| 2 Desktops | G4–G6 | Launch "Dev" PowerToys Workspace · desktop ← · → | same | cyan |
| 3 Tools | G7–G9 | Command Palette · Text Extractor · Color Picker | same | yellow |
| 4 Build/Run | G10–G12 | media prev/play/next | Build · Debug · Stop | green (stop orange) |
| 5 Git | G13–G15 | Snip · Clipboard history · Lock | stage all · commit · sync | purple |
| 6 Ship | G16–G18 | mute · vol− · vol+ | **Deploy** (red, far corner) · run tests · test at cursor | red/orange |

iCUE profile linked to `Code.exe` switches rows 4–6. Example bindings in `examples/`.

## Status

- [x] Daemon: HTTP API, state machine, breathing/fade, reconnect-on-session-change. Smoke-tested without hardware.
- [x] Extension: compiles, packages (`gkeys-lights-0.1.0.vsix`).
- [x] Arranger: planner tested on synthetic scenarios; `--list`/`--dry-run` verified on the real desktop.
- [ ] Arranger has not yet moved real windows (only dry runs so far).
- [ ] **Not yet run against the real keyboard / iCUE** (iCUE wasn't running when this was built).

## Open questions – answer by running `daemon/spike_test.py`
1. Does the original K95 RGB expose G1–G18 in the SDK's G-key LED group?
2. Shared mode: does coloring only G10 leave other keys on the iCUE profile?
3. Does alpha=0 return a key to the profile color (vs. black)? If black, idle
   must instead stop sending that LED or call `release_control` + re-request.
4. Do G-key presses arrive as `CEI_KeyEvent`? If yes, the daemon could handle
   presses itself (no iCUE macro needed) – see roadmap.

## Gotchas
- Compound tasks (`dependsOn`) have no process/exit code; extension infers
  failure from any child exiting non-zero. Prefer a single shell task
  (`npm run build && npm run deploy`).
- Background/watch tasks never end → would breathe forever. Don't bind them.
- F5 debugging isn't a task; tracked via debug session events (`active` → `idle`).

## Roadmap ideas
- SDK key events → daemon-side actions for non-VS Code keys.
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
run-daemon.cmd                              # background (pythonw), logs to gkeys.log

cd vscode-extension
npm install && npm run compile && npm run package
code --install-extension gkeys-lights-0.1.0.vsix
```
