# G-Key Lights

Status-aware lighting for Corsair K95 G-keys: press a key to build, run or debug
the open VS Code project. The key breathes while the job runs, then turns green
or red depending on the result.

- `daemon/` – Python service that colors individual G-keys via the iCUE SDK.
- `vscode-extension/` – runs per-project actions from the G-keys and reports their
  status to the daemon.
- `scripts/` – install the extension and run the daemon.
- `examples/` – keybindings, tasks and settings to copy into VS Code.

## Installer

```
scripts\build-installer.cmd -InstallInno    # first time: also installs Inno Setup
scripts\build-installer.cmd                 # -> dist\gkeys-lights-setup-<VERSION>.exe
```
Needs Python 3.14 and Node.js to build; the installed app needs neither. The
installer is per user (no admin rights). It offers **Start G-Key Lights with
Windows** (on), a **Start menu** entry (on), a **desktop shortcut** (off) and installing
the VS Code extension. Enable the SDK in iCUE as below.

- While it runs, G-Key Lights has an icon in the taskbar's notification area. Click it
  to open the editor; right-click for **Open editor**, **Restart daemon** and **Quit**.
  Windows may first put the icon under the ^ arrow; drag it onto the taskbar to keep it there.
- The Start menu entry and desktop shortcut open the editor, and start G-Key Lights first
  if it isn't running.
- The installed config is `%APPDATA%\G-Key Lights\config.json`, created from
  `daemon\config.json` as it was at build time. Updates and uninstalling keep it, and so
  does what it learned about your windows (`window-memory.json`, `displays.json` next to it).
- The log is `%LOCALAPPDATA%\G-Key Lights\gkeys.log`.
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
   keybindings.

**Editor:** `scripts/run-gui.cmd` edits key colors, actions, status effects and which
program belongs in each FancyZones tile. It uses Qt (PySide6, installed with the other
requirements).

- Changes save by themselves and apply to the running daemon. **Undo** (Ctrl+Z) steps
  back. Something unfinished, such as an action without its target, is marked and not
  saved until it is complete.
- While you choose a color, the key on the keyboard and in the window follow it.
- A tile's program can have **low** priority: it still goes to that tile, but when every
  tile is taken, a leftover window goes on top of it.
- Drag a key onto another to swap their settings. VS Code keybindings and
  `gkeys.keys` name keys (`"key": "G10"`), so update those if you move one of the
  build, run or debug keys.
- Action **Snap the active window to the grid** presses Win+Left/Right/Up/Down. With
  FancyZones' *Override Windows Snap* on, that moves the window between tiles (Up and
  Down also need *move windows based on position*).

Nothing needs to be bound in iCUE. Each key's resting color, action and per-app
actions are under `keys` in `daemon/config.json`; while the daemon runs, it handles the
G-keys that have an action. `trigger` is an optional extra keyboard shortcut.

## Build, run and debug

| Key | Action | Without any project settings |
|---|---|---|
| G7 | `stageAndMessage` | stage all changes in the open repo and submodules, then generate AI commit messages |
| G8 | `commitAndPush` | commit staged changes and push to remote across submodules and the parent repo |
| G9 | `install` | the task named `install`: build, make the installer or package, install it |
| G10 | `build` | the default build task |
| G11 | `run` | build, then the program without the debugger |
| G12 | `installer` | the task named `installer` |
| – | `debug` | build, then the program with the debugger (no key by default; assign one in `gkeys.keys`) |

- Press a key again to stop what it started.
- If a project leaves more than one choice, the first press asks and the answer is
  remembered for that project. **G-Keys: Show and Change Key Actions** lists what
  every key does here and changes those answers.
- The automatic build is skipped when the launch configuration has its own
  `preLaunchTask`, or when no build is known.

**Per project**, define actions in `.vscode/settings.json`. Any name works, and
`gkeys.keys` puts it on a key:

```jsonc
{
  "gkeys.actions": {
    "installer": [ { "action": "build" }, { "task": "make installer" } ],
    "flash": { "task": "upload firmware" }
  },
  "gkeys.keys": { "G8": "flash" }
}
```

An action is one step or a list that stops at the first failure: `task`, `run`
(launch configuration without the debugger), `debug`, `command`, or `action`
(another action). Actions defined here run exactly what they say, with no automatic
build. All forms are shown in `examples/settings.jsonc`.

A new key also needs, once: an entry in `daemon/config.json` that sends a key combo
in VS Code (the editor can do this), and a `gkeys.press` binding for that combo.

## Which keys are lit

The keys show the focused window. Each VS Code window has its own running, result
and availability state, so projects with the same task names don't mix: switching
windows switches the keys, and a build carries on (and keeps its result) while you
look at another window. A success starts fading only once you have seen it.

A key is lit only when pressing it would do something in that window.

- Keys that only have per-program actions (G9–G12) are off in other programs, also
  while a build runs in a VS Code window behind.
- In VS Code, a key is lit only if this project is set up for it: a build task, an
  `install` or `installer` task, a launch configuration, or an action in the settings whose tasks
  and launch configurations all exist. Tasks that VS Code or an extension detects
  (npm scripts, `tsconfig.json`) count. Plain F5 on an open file does not.
- Keys with `"needs_report": true` in `daemon/config.json` (G9–G12) are also off in a
  window that has not said what it can do: one not reloaded since the extension was
  installed or updated, or in Restricted Mode. Add it to any new build or run key.
- A key that needs you to choose between fitting tasks or configurations is lit.
- An off key can still be pressed; that is how you pick something unusual for it.
  Running and result colors show on it as usual.
- States sent without a window (scripts, window tidying) show whatever is in front.

Put keys in your **user** `gkeys.keys` and define only the actions per project. Without
`needs_report`, a key listed in one project's settings alone keeps its color in others.

## Key states

| State | Effect | Set when |
|---|---|---|
| idle | the key's resting color, or the iCUE profile color; off if it has nothing to do | default; stopped; program ended normally |
| running | breathing blue | building, or another job |
| success | green, fades after 10 s | the job succeeded |
| failed | red until next run | non-zero exit |
| active | solid cyan | program running or being debugged |

Colors and timings: `daemon/config.json`.

## Volume wheel

The wheel sends MIDI to Genelec GLM instead of changing Windows volume
(`volume_wheel` in `daemon/config.json`; set `enabled` to `false` to turn it off).

## Tidy windows

G1 (or `Ctrl+Alt+Shift+F12`) arranges every window into your
FancyZones zones across all monitors so everything is visible, moving as few
windows as possible. Priorities, preferred monitors and the order in which
monitors are filled live under `arrange` in `daemon/config.json`.

Press the same key again within 15 seconds (`arrange.cycle_window_s`) and windows of the
same program trade places, so hidden ones come forward in turn. The first press
only tidies. Windows that find no free tile go on top of tiles marked low priority.
A tidy key's **Keep active window on top** switch (`"keep_active_on_top": true` in its
action) leaves the active window in front of its tile on those repeat presses; its program's
other windows take turns in the other places.

Between presses the daemon watches your windows (each switch is `true` unless set to `false`
under `arrange`):

- `learn`: it notes which windows you use most and where you snap or drag each program.
  A tidy then puts busy windows first and sends windows back to where they were, or to where
  you usually put that program.
- `place_new`: a window that opens goes straight to a free tile (its program's tile, your usual
  tile for it, else the nearest free one). Other windows stay put. A rule with
  `"place_new": false` leaves that program's windows alone.
- `restore_displays`: when monitors sleep or a TV is switched off and Windows piles the windows
  onto the remaining screens, they go back where they were once that monitor setup returns.

`GET /memory` shows what it has learned; `POST /displays/restore` puts windows back now.

```
cd daemon
python arranger.py --list      # what it sees
python arranger.py --dry-run   # what it would do
python arranger.py --dry-run --cycle   # what a repeat press would do
python display_restore.py --list       # monitor setup and the window positions it would save
```

## Use from anything else

```
curl -X POST localhost:47800/led -d "{\"key\":\"G13\",\"state\":\"active\"}"
```
