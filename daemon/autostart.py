"""'Start with Windows': the daemon's entry in the user's Run key.

The editor's checkbox and the installer (through `gkeys_daemon.py --autostart`)
both go through here. Task Manager's Startup tab disables an entry without
removing it, by writing a flag under StartupApproved, so that is read as well.

installer/setup.iss repeats the key names and value name; keep them in step.
"""

from __future__ import annotations

import winreg

import app_paths

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
VALUE_NAME = "GKeyLights"
MAX_COMMAND = 260  # Windows ignores longer Run entries


def _read(key: str, name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def _delete(key: str, name: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except FileNotFoundError:
        pass


class Autostart:
    def __init__(self, command: str | None = None, run_key: str = RUN_KEY,
                 approved_key: str = APPROVED_KEY, name: str = VALUE_NAME):
        self._command = command
        self.run_key, self.approved_key, self.name = run_key, approved_key, name

    @property
    def command(self) -> str:
        return self._command or app_paths.daemon_command()

    def is_enabled(self) -> bool:
        """True if Windows will start the daemon at sign-in. Raises OSError."""
        if _read(self.run_key, self.name) is None:
            return False
        state = _read(self.approved_key, self.name)
        # first byte odd (normally 3) = disabled in Task Manager or Settings
        return not (isinstance(state, bytes) and state and state[0] & 1)

    def set(self, on: bool) -> None:
        """Turn it on (for this copy of the daemon) or off. Raises OSError."""
        if on:
            command = self.command
            if len(command) > MAX_COMMAND:
                raise OSError(f"The start command is longer than {MAX_COMMAND} characters; "
                              "move the program to a shorter folder.")
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.run_key, 0,
                                    winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, self.name, 0, winreg.REG_SZ, command)
        else:
            _delete(self.run_key, self.name)
        _delete(self.approved_key, self.name)  # forget an earlier "Disabled"
