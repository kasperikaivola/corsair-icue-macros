# G-Key Lights

Status-aware lighting for Corsair K95 G-keys: a key breathes while its VS Code
task runs, then turns green or red depending on the result.

- `daemon/` – Python service that colors individual G-keys via the iCUE SDK.
- `vscode-extension/` – reports VS Code task and debug status to the daemon.
- `scripts/` – install the extension and run the daemon.
- `examples/` – keybindings, tasks and settings to copy into VS Code.

## Installer

```
scripts\build-installer.cmd -InstallInno    # first time: also installs Inno Setup
scripts\build-installer.cmd                 # -> dist\gkeys-lights-setup-<VERSION>.exe
```
Needs Python 3.14 and Node.js to build; the installed app needs neither. The
installer is per user (no admin rights) and offers **Start G-Key Lights with
Windows** and installing the VS Code extension. Enable the SDK in iCUE as below.

- The installed config is `%APPDATA%\G-Key Lights\config.json`, created from
  `daemon\config.json` as it was at build time. Updates and uninstalling keep it.
- The log is `%LOCALAPPDATA%\G-Key Lights\gkeys.log`.
- The Start menu has the editor and shortcuts to start and stop the daemon.
- Uninstalling leaves the VS Code extension installed.
- The version comes from `VERSION`. The installer isn't signed, so Windows may
  warn about it on another PC.

## Start with Windows

Tick **Start with Windows** at the bottom of the editor (or in the installer). It
applies at once and starts the daemon at sign-in: the installed one, or the one
in this folder when the editor runs from source. Task Manager's Startup tab shows
and can disable it. If you made a `shell:startup` shortcut earlier, delete it.

## Setup from source

1. **iCUE:** Settings → enable **SDK**.
2. **Daemon**
   ```
   scripts\run-daemon.cmd            # set up Python on first run, then (re)start in the background
   scripts\run-daemon.cmd -Console   # run in this window with verbose logging
   scripts\run-daemon.cmd -Stop
   ```
   To start at login, tick **Start with Windows** in the editor.
   To check what your keyboard supports, run `daemon\.venv\Scripts\python daemon\spike_test.py`.
3. **Extension**
   ```
   scripts\install-extension.cmd                # VS Code Insiders, or stable if that's all you have
   scripts\install-extension.cmd -Editor code   # a specific editor
   ```
   Run **G-Keys: Check Daemon Connection** from the command palette.
4. **VS Code bindings:** copy from `examples/keybindings.jsonc` into your user
   keybindings and `examples/tasks.json` into a project's `.vscode/`.

**Editor:** `scripts/run-gui.cmd` edits key colors, actions, status effects and which
program belongs in each FancyZones tile. It uses Qt (PySide6, installed with the other
requirements).

- Changes save by themselves and apply to the running daemon. **Undo** (Ctrl+Z) steps
  back. Something unfinished, such as an action without its target, is marked and not
  saved until it is complete.
- While you choose a color, the key on the keyboard and in the window follow it.
- Drag a key onto another to swap their settings. VS Code keybindings and tasks name
  keys (`"key": "G10"`), so update those if you move a key with task lights.
- Action **Snap the active window to the grid** presses Win+Left/Right/Up/Down. With
  FancyZones' *Override Windows Snap* on, that moves the window between tiles (Up and
  Down also need *move windows based on position*).

Nothing needs to be bound in iCUE. Each key's resting color, action and per-app
actions are under `keys` in `daemon/config.json`; while the daemon runs, it handles the
G-keys that have an action. `trigger` is an optional extra keyboard shortcut.

## Key states

| State | Effect | Set when |
|---|---|---|
| idle | the key's resting color, or the iCUE profile color | default |
| running | breathing blue | task started |
| success | green, fades after 10 s | exit code 0 |
| failed | red until next run | non-zero exit |
| active | solid cyan | debug session running |

Colors and timings: `daemon/config.json`.

## Volume wheel

The wheel sends MIDI to Genelec GLM instead of changing Windows volume
(`volume_wheel` in `daemon/config.json`; set `enabled` to `false` to turn it off).

## Tidy windows

G1 (or `Ctrl+Alt+Shift+F12`) arranges every window into your
FancyZones zones across all monitors so everything is visible, moving as few
windows as possible. Priorities, preferred monitors and the order in which
monitors are filled live under `arrange` in `daemon/config.json`.

```
cd daemon
python arranger.py --list      # what it sees
python arranger.py --dry-run   # what it would do
```

## Use from anything else

```
curl -X POST localhost:47800/led -d "{\"key\":\"G13\",\"state\":\"active\"}"
```
