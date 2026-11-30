# G-Key Lights

Status-aware lighting for Corsair K95 G-keys: a key breathes while its VS Code
task runs, then turns green or red depending on the result.

- `daemon/` – Python service that colors individual G-keys via the iCUE SDK.
- `vscode-extension/` – reports VS Code task and debug status to the daemon.
- `scripts/` – install the extension and run the daemon.
- `examples/` – keybindings, tasks and settings to copy into VS Code.

## Setup

1. **iCUE:** Settings → enable **SDK**.
2. **Daemon**
   ```
   scripts\run-daemon.cmd            # set up Python on first run, then (re)start in the background
   scripts\run-daemon.cmd -Console   # run in this window with verbose logging
   scripts\run-daemon.cmd -Stop
   ```
   To start at login, put a shortcut to `scripts\run-daemon.cmd` in `shell:startup`.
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
program belongs in each FancyZones tile. Saving applies to the running daemon.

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
