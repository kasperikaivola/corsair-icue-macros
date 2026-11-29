# G-Key Lights

Status-aware lighting for Corsair K95 G-keys: a key breathes while its VS Code
task runs, then turns green or red depending on the result.

- `daemon/` – Python service that colors individual G-keys via the iCUE SDK.
- `vscode-extension/` – reports VS Code task and debug status to the daemon.
- `examples/` – keybindings, tasks and settings to copy into VS Code.

## Setup

1. **iCUE:** Settings → enable **SDK**.
2. **Daemon**
   ```
   cd daemon
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   .venv\Scripts\python spike_test.py     # first: check your keyboard supports everything
   .venv\Scripts\python gkeys_daemon.py   # then run it
   ```
   To start at login, put a shortcut to `daemon\run-daemon.cmd` in `shell:startup`.
3. **Extension**
   ```
   code --install-extension vscode-extension\gkeys-lights-0.1.0.vsix
   ```
   Run **G-Keys: Check Daemon Connection** from the command palette.
4. **VS Code bindings:** copy from `examples/keybindings.jsonc` into your user
   keybindings and `examples/tasks.json` into a project's `.vscode/`.
5. **iCUE G-keys:** in a profile linked to `Code.exe`, give each G-key a
   *Keystroke* action matching its keybinding (e.g. G10 → `Ctrl+Alt+Shift+F5`).

## Key states

| State | Effect | Set when |
|---|---|---|
| idle | iCUE profile color | default |
| running | breathing blue | task started |
| success | green, fades after 10 s | exit code 0 |
| failed | red until next run | non-zero exit |
| active | solid cyan | debug session running |

Colors and timings: `daemon/config.json`.

## Tidy windows

`Ctrl+Alt+Shift+F12` (bind it to G1 in iCUE) arranges every window into your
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
