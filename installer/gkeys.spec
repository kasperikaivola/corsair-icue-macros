# PyInstaller: the daemon and the editor as two windowed exes sharing one folder.
# Run through scripts\build-installer.cmd, which sets GKEYS_VERSION.
import os

from PyInstaller.utils.hooks import collect_dynamic_libs
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

DAEMON = os.path.join(os.path.dirname(SPECPATH), "daemon")
VERSION = os.environ["GKEYS_VERSION"]
ICON = os.path.join(DAEMON, "assets", "gkeys.ico")
# The config a new installation starts with (app_paths.config_path copies it), and the
# icon the tray and the editor's windows load (app_paths.asset_path).
DEFAULTS = [(os.path.join(DAEMON, "config.json"), "defaults"), (ICON, "assets")]


def version_info(name: str, description: str) -> VSVersionInfo:
    """Windows shows the description in Task Manager, also on its Startup tab."""
    numbers = tuple(([int(p) for p in VERSION.split(".")] + [0, 0, 0, 0])[:4])
    strings = {
        "FileDescription": description,
        "FileVersion": VERSION,
        "InternalName": name,
        "OriginalFilename": f"{name}.exe",
        "ProductName": "G-Key Lights",
        "ProductVersion": VERSION,
    }
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
        kids=[
            StringFileInfo([StringTable("040904B0",
                                        [StringStruct(k, v) for k, v in strings.items()])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )


def program(script: str, name: str, description: str, **options):
    a = Analysis([os.path.join(DAEMON, script)], pathex=[DAEMON], datas=DEFAULTS, **options)
    exe = EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name=name, console=False,
              upx=False, icon=ICON, version=version_info(name, description))
    return exe, a.binaries, a.datas


def without_unused_qt(files):
    """Drop large Qt parts a widgets-only program never loads."""
    unused = ("opengl32sw.dll", "qt6pdf.dll", "qpdf.dll", "qt6quick.dll", "qt6qml",
              "qt6virtualkeyboard", "qtvirtualkeyboard", "qt6opengl.dll")

    def keep(destination: str) -> bool:
        path = destination.replace("\\", "/").lower()
        if "pyside6/translations/" in path:
            return False  # the editor is English only
        return not path.rsplit("/", 1)[-1].startswith(unused)

    return [f for f in files if keep(f[0])]


daemon_exe, daemon_binaries, daemon_datas = program(
    "gkeys_daemon.py", "gkeys-daemon", "G-Key Lights",
    binaries=collect_dynamic_libs("cuesdk"), excludes=["tkinter", "PySide6", "shiboken6"])
gui_exe, gui_binaries, gui_datas = program(
    "gui.py", "gkeys-gui", "G-Key Lights editor", excludes=["tkinter", "cuesdk"])

COLLECT(
    daemon_exe, daemon_binaries, daemon_datas,
    gui_exe, without_unused_qt(gui_binaries), without_unused_qt(gui_datas),
    upx=False,
    name="GKeys",
)
