"""Where things live, running from source or as the installed exes.

From source everything stays next to the code. Installed, the program folder is
replaced by every update, so the config and log live in the user's profile.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

APP_NAME = "G-Key Lights"
DAEMON_EXE = "gkeys-daemon.exe"
GUI_EXE = "gkeys-gui.exe"
FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(__file__).resolve().parent


def _user_folder(variable: str) -> Path:
    return Path(os.environ.get(variable) or Path.home()) / APP_NAME


def seed_config(path: Path, default: Path) -> None:
    """Create `path` from `default` unless it exists. Never overwrites, and never
    leaves a half-written file for the other program to read."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    shutil.copyfile(default, tmp)
    try:
        os.rename(tmp, path)  # on Windows this fails rather than replaces
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def config_path() -> Path:
    """The config.json to use when none is named."""
    if not FROZEN:
        return HERE / "config.json"
    path = _user_folder("APPDATA") / "config.json"
    seed_config(path, Path(sys._MEIPASS) / "defaults" / "config.json")
    return path


def log_path() -> Path:
    if not FROZEN:
        return HERE / "gkeys.log"
    return _user_folder("LOCALAPPDATA") / "gkeys.log"


def asset_path(name: str) -> Path:
    """A file shipped with the program, such as its icon."""
    return (Path(sys._MEIPASS) if FROZEN else HERE) / "assets" / name


def _pythonw() -> Path:
    pythonw = HERE / ".venv" / "Scripts" / "pythonw.exe"
    return pythonw if pythonw.exists() else Path(sys.executable).with_name("pythonw.exe")


def gui_launch_parts() -> tuple[str, list[str]]:
    """(executable, args) to start the editor without a console window."""
    if FROZEN:
        return str(Path(sys.executable).with_name(GUI_EXE)), []
    return str(_pythonw()), [str(HERE / "gui.py")]


def daemon_launch_parts() -> tuple[str, list[str]]:
    """(executable, args) to start this copy of the daemon without a window."""
    if FROZEN:
        return str(Path(sys.executable).with_name(DAEMON_EXE)), []
    return str(_pythonw()), [str(HERE / "gkeys_daemon.py"), "--log-file", str(log_path())]


def daemon_command() -> str:
    """The command line that starts this copy of the daemon without a window."""
    exe, args = daemon_launch_parts()
    if not args:
        return f'"{exe}"'
    return " ".join(f'"{a}"' if a != "--log-file" else a for a in (exe, *args))
