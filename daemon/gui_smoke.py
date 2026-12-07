"""`gui.py --smoke`: exercise the whole editor without showing or focusing a window.

Widgets carry WA_DontShowOnScreen, so they are laid out and painted but never reach the
screen. The editor saves by itself, so it works on a copy of the given config; the daemon,
dialogs and Start with Windows are stand-ins, and the monitor reading is made up.
"""

from __future__ import annotations

import copy
import ctypes
import json
import os
import shutil
import sys
import tempfile
import time
import traceback

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QPushButton

import gui_model as gm
import gui_widgets
from gui_dialogs import RealDialogs, StubAutostart

SNAPSHOT = {
    "monitors": [
        {"name": "DEL4080", "title": "DELL U2713HM", "rect": [-1920, 0, 0, 1080],
         "work": [-1920, 0, 0, 1040], "layout": "Inverse Priority Grid", "layout_id": "{aaa}",
         "zones": [[-1920, 0, -640, 1040], [-640, 0, 0, 520], [-640, 520, 0, 1040]],
         "managed": True, "ignored": False,
         "layout_options": [
             {"id": "{aaa}", "name": "Inverse Priority Grid",
              "zones": [[-1920, 0, -640, 1040], [-640, 0, 0, 520], [-640, 520, 0, 1040]]},
             {"id": "{alt}", "name": "Horizontal 2",
              "zones": [[-1920, 0, -960, 1040], [-960, 0, 0, 1040]]},
         ]},
        {"name": "SAM0BC9", "title": "Odyssey G5", "rect": [0, 0, 2560, 1440],
         "work": [0, 0, 2560, 1400], "layout": "Overlap", "layout_id": "{bbb}",
         "zones": [[0, 0, 1700, 1400], [1280, 0, 2560, 700], [1700, 700, 2560, 1400],
                   [2400, 1300, 2420, 1320]],
         "managed": True, "ignored": False},
        {"name": "DELD070", "title": "DELL S2722", "rect": [2560, -300, 4000, 2260],
         "work": [2560, -300, 4000, 2220], "layout": "Vertical 3", "layout_id": "rows:3",
         "zones": [[2560, -300, 4000, 550], [2560, 550, 4000, 1400], [2560, 1400, 4000, 2220]],
         "managed": True, "ignored": False},
        {"name": "PHL01EA", "title": "Philips TV", "rect": [4000, 0, 5920, 1080],
         "work": [4000, 0, 5920, 1040], "layout": "Grid", "layout_id": "{ccc}",
         "zones": [[4000, 0, 4960, 1040], [4960, 0, 5920, 1040]],
         "managed": True, "ignored": True},
        {"name": "ACI28A3", "title": "ASUS", "rect": [0, 1440, 800, 1800],
         "work": [0, 1440, 800, 1800], "layout": "", "layout_id": "",
         "zones": [], "managed": False, "ignored": False},
    ],
    "programs": ["Code - Insiders.exe", "firefox.exe", "Spotify.exe"],
}


class FakeDaemon:
    """Stands in for gm.DaemonClient and records what it is asked to do."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.reload_reply = gm.Reply(True, 200, {"ok": True})

    def _record(self, *call, data=None):
        self.calls.append(call)
        return gm.Reply(True, 200, data or {"ok": True})

    def health(self):
        return gm.Reply(True, 200, {"connected": True, "device": "stand-in", "macro_keys": True})

    def reload(self):
        self.calls.append(("reload",))
        return self.reload_reply

    def led(self, key, state, color=None):
        return self._record("led", key, state)

    def preview(self, key, color):
        return self._record("preview", key, list(color) if color else None)

    def macro(self, key, app=None):
        return self._record("macro", key, app)

    def arrange(self, dry_run=False, preset=None, default_preset=gm.DEFAULT_PRESET):
        args = ("arrange", dry_run) if not preset or preset == default_preset else ("arrange", dry_run, preset)
        return self._record(*args, data={"actions": [], "moves": 0, "windows": 0})


def visible_windows_of_process() -> list[str]:
    """Titles of this process's visible top-level windows (used to prove smoke shows none)."""
    found: list[str] = []
    u = ctypes.WinDLL("user32")
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.EnumWindows.argtypes = [proc, ctypes.c_void_p]
    ignore_classes = {"UAC_InputIndicatorOverlayWnd", "UAC Input Indicator", "IME", "MSCTFIME UI"}

    def cb(hwnd, _lp):
        owner = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == os.getpid() and u.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cls, 256)
            if cls.value in ignore_classes:
                return True
            buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(hwnd, buf, 256)
            found.append(buf.value or "<untitled>")
        return True

    u.EnumWindows(proc(cb), None)
    return found


def foreground_is_ours() -> bool:
    u = ctypes.WinDLL("user32")
    u.GetForegroundWindow.restype = ctypes.c_void_p
    u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    hwnd = u.GetForegroundWindow()
    if not hwnd:
        return False
    owner = ctypes.c_ulong(0)
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    return owner.value == os.getpid()


def pump(seconds: float = 0.0, until=None) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + seconds
    app.processEvents()
    while time.monotonic() < deadline and not (until and until()):
        time.sleep(0.01)
        app.processEvents()


def press(widget, key, vk: int = 0, modifiers=Qt.NoModifier, release: bool = False) -> None:
    kind = QEvent.KeyRelease if release else QEvent.KeyPress
    QApplication.sendEvent(widget, QKeyEvent(kind, key, modifiers, 0, vk, 0))


def click(dialog, text: str) -> None:
    for w in dialog.findChildren(QPushButton):
        if w.text() == text:
            w.click()
            return
    raise AssertionError(text)


def drag_onto(source, target) -> bool:
    """Deliver the events a drag of one key tile onto another ends with."""
    data = source.drag_data()
    enter = QDragEnterEvent(QPoint(5, 5), Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier)
    enter.ignore()
    QApplication.sendEvent(target, enter)
    if not enter.isAccepted():
        return False
    assert target.drop_target
    assert not target.grab().isNull()  # paints the drop outline
    drop = QDropEvent(QPointF(5, 5), Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(target, drop)
    assert not target.drop_target
    return True


def mouse(widget, kind, pos: QPoint, held=Qt.LeftButton, modifiers=Qt.NoModifier) -> None:
    button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
    QApplication.sendEvent(widget, QMouseEvent(
        kind, QPointF(pos), QPointF(widget.mapToGlobal(pos)), button, held, modifiers))


def drag_tile(view, src, dst, modifiers=Qt.NoModifier, cancel: bool = False) -> str:
    """Drag one layout tile onto another with mouse events; returns the label shown."""
    def center(key) -> QPoint:
        x1, y1, x2, y2 = dict(view.tiles)[key]
        return QPoint(int((x1 + x2) / 2), int((y1 + y2) / 2))
    start, end = center(src), center(dst)
    mouse(view, QEvent.MouseButtonPress, start)
    mouse(view, QEvent.MouseMove, start + QPoint(8, 8), modifiers=modifiers)
    mouse(view, QEvent.MouseMove, end, modifiers=modifiers)
    shown = view.drag_label() if view._dragging else ""
    assert view.grab() is not None
    if cancel:
        press(view, Qt.Key_Escape)
    mouse(view, QEvent.MouseButtonRelease, end, Qt.NoButton, modifiers)
    return shown


def check_mouse(app) -> None:
    """A click selects; moving while pressed starts a drag instead of clicking."""
    tile, start = app.cells["G7"], QPoint(20, 20)
    app.select("G1")
    mouse(tile, QEvent.MouseButtonPress, start)
    mouse(tile, QEvent.MouseMove, start + QPoint(1, 1))  # a shaky click is still a click
    mouse(tile, QEvent.MouseButtonRelease, start + QPoint(1, 1), Qt.NoButton)
    assert app.selected == "G7"

    started: list = []

    class Drag(gui_widgets.QDrag):  # the real one waits for the user
        def exec(self, *_actions):
            started.append((bytes(self.mimeData().data(gui_widgets.KEY_MIME)),
                            self.pixmap().isNull()))
            return Qt.IgnoreAction

    real, gui_widgets.QDrag = gui_widgets.QDrag, Drag
    try:
        app.select("G1")
        mouse(tile, QEvent.MouseButtonPress, start)
        mouse(tile, QEvent.MouseMove, start + QPoint(60, 0))
        mouse(tile, QEvent.MouseButtonRelease, start + QPoint(60, 0), Qt.NoButton)
    finally:
        gui_widgets.QDrag = real
    assert started == [(b"G7", False)], started
    assert app.selected == "G1" and not tile.isDown(), "a drag must not also click"


def exercise(app, daemon: FakeDaemon) -> None:
    def quiet(stage: str) -> None:
        pump()
        wins = visible_windows_of_process()
        assert not wins, f"{stage}: this process has visible windows: {wins}"
        assert not foreground_is_ours(), f"{stage}: this process took the foreground"

    def set_type(kind: str) -> None:
        app.type_box.setCurrentIndex(app.type_box.findData(kind))

    def disk() -> dict:
        with open(app.config_path, "rb") as f:
            return json.loads(f.read().decode("utf-8-sig"))

    def settle() -> None:
        """Wait until autosave has written everything and the daemon has answered."""
        pump(6, until=lambda: not app.doc.dirty and not app.reloads)
        assert not app.doc.dirty and not app.reloads, app.save_problem

    assert app.doc is not None, app.load_error
    original = disk()
    quiet("startup")
    for name in gm.KEY_NAMES:
        app.cells[name].click()
        assert app.selected == name and app.cells[name].selected
    assert sum(t.selected for t in app.cells.values()) == 1
    app.select("G1")
    press(app.cells["G1"], Qt.Key_Down)
    assert app.selected == "G4"
    press(app.cells["G4"], Qt.Key_End)
    assert app.selected == "G18"
    for i in range(app.tabs.count()):
        app.tabs.setCurrentIndex(i)
        pump()
    pump(0.8)
    assert not app.doc.dirty and disk() == original, "looking around must change nothing"
    assert not app.undo_btn.isEnabled()
    quiet("keys and tabs")

    # edits are saved by themselves once they pause, then the daemon is told
    app.tabs.setCurrentIndex(0)
    app.select("G3")
    daemon.calls.clear()
    app.label_edit.setText("Smoke")
    assert app.doc.dirty and app.saved_lbl.text() == "Saving..." and disk() == original
    settle()
    assert disk()["keys"]["G3"]["label"] == "Smoke" and ("reload",) in daemon.calls
    assert "Saved" in app.saved_lbl.text() and app.undo_btn.isEnabled()
    app.hex_edit.setText("#123456")
    tile = app.cells["G3"]
    assert (tile.title, tile.label, tile.fill) == ("G3", "Smoke", "#123456")
    settle()

    # every action type shows its page and edits the model
    for kind in gm.ACTION_TYPES:
        set_type(kind)
        assert [k for k, w in app.action_pages.items() if not w.isHidden()] == [kind]
    set_type("snap")
    for direction in ("up", "down", "right", "left"):
        app.snap_box.setCurrentIndex(app.snap_box.findData(direction))
        assert app.doc.get_action("G3") == {"type": "snap", "direction": direction}
    assert "snap left" in tile.summary
    set_type("powertoys")
    app.pt_box.setCurrentIndex(app.pt_box.findData("color_picker"))
    assert app.doc.get_action("G3") == {"type": "powertoys", "tool": "color_picker"}
    assert "Color Picker" in tile.summary
    set_type("snap")
    settle()

    # something unfinished is not written, and says why
    set_type("run")
    assert app.save() is False and "G3" in app.save_problem
    assert tile.title == "G3 !" and "Not saved" in app.saved_lbl.text()
    assert disk()["keys"]["G3"]["action"]["type"] == "snap"
    app.cmd_edit.setPlainText("notepad.exe\n\nfile.txt")
    assert app.doc.get_action("G3")["command"] == ["notepad.exe", "file.txt"]
    settle()
    assert disk()["keys"]["G3"]["action"]["type"] == "run" and tile.title == "G3"
    set_type("open")
    app.dlg.answers["openfile"] = "C:/Windows/notepad.exe"
    app.browse_target_file()
    assert app.doc.get_action("G3")["target"] == r"C:\Windows\notepad.exe"
    set_type("keys")
    app.keys_edit.setText("ctrl+alt+f9")
    app.trigger_edit.setText("ctrl+alt+shift+f12")  # G1's, if the config has it
    dups = app.doc.duplicate_triggers().get("G3")
    if dups:
        assert tile.strong_tag and all(app.cells[k].strong_tag for k in dups if k in app.cells)
        assert app.trigger_edit.property("invalid") and app.save() is False
    app.trigger_edit.setText("ctrl+alt+shift+f9")
    # per-app actions: add, edit, switch scope, remove (stub dialogs answer for the user)
    app.dlg.answers["text"] = gm.SUGGESTED_APP
    app.add_app()
    assert app.sel_app == gm.SUGGESTED_APP and app.doc.get_apps("G3")
    set_type("keys")
    app.keys_edit.setText("ctrl+alt+shift+f5")
    assert app.doc.get_action("G3", gm.SUGGESTED_APP)["keys"] == "ctrl+alt+shift+f5"
    app.app_box.setCurrentIndex(0)
    assert app.sel_app is None and app.keys_edit.text() == "ctrl+alt+f9"
    app.app_box.setCurrentIndex(app.app_box.findText(gm.SUGGESTED_APP))
    app.remove_app()
    assert not app.doc.get_apps("G3") and app.sel_app is None
    app.hex_edit.setText("#zz")  # invalid input marks the field; the old color stays
    assert app.hex_edit.property("invalid") and app.doc.key_color("G3") == [0x12, 0x34, 0x56]
    app.hex_edit.setText("#123456")
    settle()
    assert not [c for c in app.dlg.calls if c[0] in ("error", "warning")]
    quiet("editing")

    # undo goes back one save at a time, all the way to the start
    app.label_edit.setText("Second")
    settle()
    app.undo()
    settle()
    assert disk()["keys"]["G3"]["label"] == "Smoke" == app.label_edit.text()
    while app.doc.can_undo:
        app.undo()
        settle()
    assert disk() == original and not app.undo_btn.isEnabled()

    # drag one key onto another to swap them
    check_mouse(app)
    app.select("G1")
    first, fifth = app.doc.get_key("G1"), app.doc.get_key("G5")
    assert drag_onto(app.cells["G1"], app.cells["G5"])
    assert app.doc.get_key("G5") == first and app.doc.get_key("G1") == fifth
    assert app.selected == "G5" and app.label_edit.text() == (first.get("label") or "")
    assert app.cells["G5"].label == (first.get("label") or "")
    if original.get("arrange", {}).get("led_key") == "G1":
        assert app.doc.data["arrange"]["led_key"] == "G5"
    assert not drag_onto(app.cells["G5"], app.cells["G5"])
    settle()
    assert "Swapped G1 and G5" in app.msg_lbl.text(), "saving must not replace the message"
    app.undo()
    settle()
    assert disk() == original
    quiet("drag and drop")

    # remove macro via button and Delete key, setting RGB off and LED idle
    rm_key = next((k for k in ("G10", *gm.KEY_NAMES)
                   if k != "G1" and not app.doc.is_key_clear(k)), "G10")
    # fields the editor doesn't manage (such as needs_report) stay
    managed = ("label", "color", "trigger", "action", "apps")
    cleared = {k: v for k, v in original["keys"].get(rm_key, {}).items() if k not in managed}
    cleared["color"] = [0, 0, 0]
    app.select(rm_key)
    assert app.remove_btn.isEnabled()
    daemon.calls.clear()
    app.remove_btn.click()
    settle()
    pump(0.3)
    assert disk()["keys"][rm_key] == cleared, disk()["keys"][rm_key]
    assert app.cells[rm_key].fill == "#000000" and not app.remove_btn.isEnabled()
    assert ("reload",) in daemon.calls and ("led", rm_key, "idle") in daemon.calls
    app.undo()
    settle()
    assert disk() == original
    app.select(rm_key)
    daemon.calls.clear()
    press(app.cells[rm_key], Qt.Key_Delete)
    settle()
    pump(0.3)
    assert disk()["keys"][rm_key] == cleared and ("led", rm_key, "idle") in daemon.calls
    app.undo()
    settle()
    assert disk() == original
    quiet("remove macro")

    # the color chooser: window and keyboard follow, nothing is saved until it closes
    app.select("G10")
    before = app.hex_edit.text()
    seen: dict = {}

    def cancel(_initial, _title, follow):
        follow("#112233")
        pump(1.0)  # longer than the autosave pause
        seen.update(tile=app.cells["G10"].fill, disk=disk(), calls=list(daemon.calls))
        follow("#445566")
        pump(0.3)
        return None

    daemon.calls.clear()
    app.dlg.answers["askcolor"] = cancel
    app.choose_key_color()
    pump(1.0)
    assert seen["tile"] == "#112233" and seen["disk"] == original
    assert ("preview", "G10", [0x11, 0x22, 0x33]) in seen["calls"]
    assert app.hex_edit.text() == before and not app.doc.dirty and disk() == original
    assert daemon.calls[-1] == ("preview", "G10", None) and ("reload",) not in daemon.calls

    def accept(_initial, _title, follow):
        follow("#445566")
        pump(0.3)
        return "#445566"

    daemon.calls.clear()
    app.dlg.answers["askcolor"] = accept
    app.choose_key_color()
    settle()
    pump(0.5)
    assert disk()["keys"]["G10"]["color"] == [0x44, 0x55, 0x66]
    # the preview ends only after the daemon has read the new color
    assert daemon.calls.index(("reload",)) < daemon.calls.index(("preview", "G10", None))
    daemon.calls.clear()
    app.choose_state_color("running")
    settle()
    pump(0.5)
    assert disk()["colors"]["running"] == [0x44, 0x55, 0x66]
    assert ("preview", "G10", [0x44, 0x55, 0x66]) in daemon.calls and app.live is None
    quiet("color chooser")

    # Test macro saves first, and runs only what the daemon accepted
    app.select("G1")
    daemon.calls.clear()
    app.label_edit.setText("Tidy again")
    app.test_macro()
    pump(5, until=lambda: any(c[0] == "macro" for c in daemon.calls))
    names = [c[0] for c in daemon.calls]
    assert names.index("reload") < names.index("macro"), names
    daemon.reload_reply = gm.Reply(False, 400, {}, "no such action")
    daemon.calls.clear()
    app.label_edit.setText("Tidy once more")
    app.test_macro()
    settle()
    pump(0.3)
    assert not any(c[0] == "macro" for c in daemon.calls) and "no such action" in app.test_msg.text()
    daemon.reload_reply = gm.Reply(True, 200, {"ok": True})

    # changes made to the file by something else are picked up, or asked about
    def write(data) -> None:
        with open(app.config_path, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else gm.dumps(data))

    other = copy.deepcopy(original)
    other["keys"]["G1"]["label"] = "From outside"
    write(other)
    app.refresh_health()
    assert app.label_edit.text() == "From outside" and not app.doc.can_undo
    write("{ half written")
    app.refresh_health()
    assert app.label_edit.text() == "From outside"  # kept, and no popup about it
    assert not any(c[0] == "error" for c in app.dlg.calls)
    write(other)
    app.reload_from_disk()
    app.label_edit.setText("Mine")
    write(original)
    app.dlg.answers["choice"] = "cancel"
    assert app.save() is False and app.dlg.calls[-1][0] == "choice" and disk() == original
    app.dlg.answers["choice"] = "overwrite"
    assert app.save() is True and disk()["keys"]["G1"]["label"] == "Mine"
    settle()
    write(original)
    app.reload_from_disk()
    quiet("outside changes")

    # effects: spin boxes take a decimal comma, bad colors are marked
    app.tabs.setCurrentIndex(1)
    assert not app.doc.dirty
    spin = app.setting_spins["breathing_period_s"]
    spin.lineEdit().setText("2,5")
    spin.interpretText()
    assert app.doc.get_setting("breathing_period_s") == 2.5
    app.setting_spins["fps"].setValue(60)
    assert app.doc.get_setting("fps") == 60 and type(app.doc.get_setting("fps")) is int
    app.state_edits["running"].setText("nope")
    assert app.state_edits["running"].property("invalid") and app.invalid
    app.state_edits["running"].setText("#010203")
    assert not app.invalid and app.doc.get_state_color("running") == [1, 2, 3]
    settle()
    assert disk()["breathing_period_s"] == 2.5
    quiet("effects")

    # both themes, live; every tab is painted
    for dark in (False, True, False, True):
        app.set_dark(dark)
        assert app.theme.dark == dark and app.dark_switch.isChecked() == dark
        assert not gm.palette_problems(app.theme.p)
        assert app.theme.p["field"] in QApplication.instance().styleSheet()
        for i in range(app.tabs.count()):
            app.tabs.setCurrentIndex(i)
            pump()
            assert not app.grab().isNull()
        quiet(f"theme dark={dark}")

    # start with Windows: applies at once, never dirties the config, shows failures
    assert isinstance(app.startup, StubAutostart), "smoke must not touch the registry"
    app.startup_switch.click()
    assert app.startup.on and app.startup_switch.isChecked() and not app.doc.dirty
    app.startup_switch.click()
    assert not app.startup.on and not app.startup_switch.isChecked()
    app.startup.error = "access denied"
    app.startup_switch.click()
    assert app.dlg.calls[-1][0] == "error" and not app.startup_switch.isChecked()
    app.startup.error = ""
    app.startup.on = True  # changed elsewhere (installer, Task Manager)
    app.refresh_startup()
    assert app.startup_switch.isChecked()
    quiet("start with Windows")

    # our dialogs, off screen and driven by code
    real = RealDialogs(app, headless=True)
    real.driver = lambda d: click(d, "Reload")
    assert real.choice("t", "m", [("Overwrite", "overwrite"), ("Reload", "reload"),
                                  ("Cancel", "cancel")], "cancel") == "reload"
    real.driver = lambda d: (d.edit.setText("firefox.exe"), click(d, "OK"))
    assert real.text("t", "m", "x") == "firefox.exe"
    real.driver = lambda d: click(d, "Cancel")
    assert real.text("t", "m", "x") is None
    real.driver = lambda d: (press(d, Qt.Key_Control, 0x11, Qt.ControlModifier),
                             press(d, Qt.Key_F8, 0x77, Qt.ControlModifier))
    assert real.record("t") == "ctrl+f8"
    real.driver = lambda d: press(d, Qt.Key_Escape, 27)
    assert real.record("t") is None
    real.driver = None
    assert real.choice("t", "m", [("A", "a")], "a") == "a"
    followed: list = []
    real.driver = lambda d: (d.setCurrentColor(Qt.red), d.accept())
    assert real.askcolor("#000000", "t", followed.append) == "#ff0000"
    assert followed == ["#ff0000"], "the chooser must report while it is open"
    quiet("dialogs")

    # window layout tab with a fake FancyZones reading (no real arranger, no real windows)
    app.tabs.setCurrentWidget(app.tab_layout)
    pump(5, until=lambda: app.snapshot is not None and not app.snap_loading)
    assert app.snapshot is not None, app.snap_error
    assert len(app.view.tiles) == 3 + 4 + 3 + 2
    editable = app.editable_keys()
    assert ("PHL01EA", 0) not in editable and ("DEL4080", 0) in editable

    def assign(key, text: str) -> None:
        app.select_tile(key)
        app.prog_box.setCurrentText(text)
        app.apply_program()

    assign(("DEL4080", 1), r"C:\Program Files\Microsoft VS Code\Code - Insiders.exe")
    assert app.doc.get_slot("DEL4080", "{aaa}", 1) == "Code - Insiders.exe"
    assign(("DEL4080", 2), "Code - Insiders.exe")
    assert app.doc.get_slots("DEL4080", "{aaa}") == {1: "Code - Insiders.exe",
                                                     2: "Code - Insiders.exe"}
    assert "Code - Insiders.exe has 2 tiles" in app.tile_usage.text()
    for key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down, Qt.Key_Tab):
        press(app.view, key)
    app.select_tile(app.view.tiles[0][0])
    assert app.step_tile(1) and app.step_tile(-1) and not app.step_tile(-1)
    assert app.view.tooltip_for(("DEL4080", 1))
    assign(("PHL01EA", 0), "x.exe")  # ignored monitor: selectable but not editable
    assert not app.sel_meta()["editable"] and not app.prog_box.isEnabled()
    assert app.doc.get_slots("PHL01EA", "{ccc}") == {}
    app.select_tile(("DEL4080", 0))  # empty tile: no priority to set
    assert not app.slot_prio_box.isEnabled()
    app.select_tile(("DEL4080", 2))
    assert app.slot_prio_box.isEnabled() and app.slot_prio_box.currentData() == "normal"
    app.slot_prio_box.setCurrentIndex(app.slot_prio_box.findData("low"))
    app.apply_slot_priority()
    assert app.doc.get_slot_priority("DEL4080", "{aaa}", 2) == "low"
    assert app.view.meta[("DEL4080", 2)]["priority"] == "low"
    assert "low priority" in app.view.tooltip_for(("DEL4080", 2))
    app.select_tile(("DEL4080", 1))
    assert app.slot_prio_box.currentData() == "normal"
    app.select_tile(("DEL4080", 2))
    assert app.slot_prio_box.currentData() == "low"
    app.clear_tile()
    assert app.doc.get_slots("DEL4080", "{aaa}") == {1: "Code - Insiders.exe"}
    assign(("SAM0BC9", 3), "firefox.exe")  # a tiny tile
    app.refresh_snapshot()  # keeps the edit
    pump(5, until=lambda: not app.snap_loading)
    assert app.doc.get_slot("SAM0BC9", "{bbb}", 3) == "firefox.exe"
    app.dlg.answers["yesno"] = True
    app.clear_monitor()
    assert app.doc.get_slots("SAM0BC9", "{bbb}") == {}
    # drag and drop between tiles: move, copy (Ctrl), cancel (Esc), not onto an ignored monitor
    code = "Code - Insiders.exe"
    assert drag_tile(app.view, ("DEL4080", 1), ("DEL4080", 0)) == f"{code}: move to tile 1"
    assert app.doc.get_slots("DEL4080", "{aaa}") == {0: code}
    assert app.sel_tile == ("DEL4080", 0)
    assert drag_tile(app.view, ("DEL4080", 0), ("SAM0BC9", 1), Qt.ControlModifier) == (
        f"{code}: copy to tile 2")
    assert app.doc.get_slot("SAM0BC9", "{bbb}", 1) == code
    assign(("DEL4080", 2), "firefox.exe")
    assert drag_tile(app.view, ("DEL4080", 2), ("DEL4080", 0)) == f"firefox.exe: swap with {code}"
    assert app.doc.get_slots("DEL4080", "{aaa}") == {0: "firefox.exe", 2: code}
    drag_tile(app.view, ("DEL4080", 0), ("DEL4080", 1), cancel=True)
    drag_tile(app.view, ("DEL4080", 0), ("PHL01EA", 0))
    drag_tile(app.view, ("DEL4080", 1), ("DEL4080", 2))  # an empty tile can't be dragged
    assert app.doc.get_slots("DEL4080", "{aaa}") == {0: "firefox.exe", 2: code}
    assert app.doc.get_slots("PHL01EA", "{ccc}") == {}
    assert not app.view._dragging
    settle()
    assert disk()["arrange"]["slots"]["DEL4080"]["{aaa}"] == {"0": "firefox.exe", "2": code}
    assert disk()["arrange"]["slots"]["SAM0BC9"]["{bbb}"] == {"1": code}
    for dark in (True, False, True):  # redraw in both themes at a few window sizes
        app.set_dark(dark)
        for w, h in ((1000, 700), (1500, 950), (900, 600), (720, 480)):
            app.resize(w, h)
            for idx in range(app.tabs.count()):
                app.tabs.setCurrentIndex(idx)
                pump()
                sc = app.tabs.widget(idx)
                assert not sc.horizontalScrollBar().isVisible(), (
                    f"horizontal scrollbar on tab {idx} at {w}x{h}")
            app.tabs.setCurrentWidget(app.tab_layout)
            pump()
            assert not app.view.grab().isNull()

    # mousewheel zoom, drag-to-pan, and reset on the layout view
    center = QPointF(app.view.width() / 2, app.view.height() / 2)
    QApplication.sendEvent(app.view, QWheelEvent(
        center, app.view.mapToGlobal(center.toPoint()), QPoint(0, 0), QPoint(0, 240),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))
    pump()
    assert app.view.zoom_level > 1.3 and not app.view.grab().isNull()
    before_pan = app.view.pan_offset
    start = QPoint(app.view.width() // 2, app.view.height() // 2)
    mouse(app.view, QEvent.MouseButtonPress, start)
    mouse(app.view, QEvent.MouseMove, start + QPoint(40, 20))
    mouse(app.view, QEvent.MouseButtonRelease, start + QPoint(40, 20), Qt.NoButton)
    assert app.view.pan_offset != before_pan
    app.view.reset_zoom()
    assert app.view.zoom_level == 1.0 and app.view.pan_offset == (0.0, 0.0)
    app.on_tidy(gm.Reply(True, 200, {"actions": ["a -> zone 1", "b -> zone 2"], "moves": 2,
                                     "windows": 5, "overlapping": 0, "dry_run": True}), True)
    assert "a -> zone 1" in app.result.toPlainText()
    app.on_tidy(gm.Reply(False, 0, None, "daemon not reachable"), False)
    assert "Failed" in app.result.toPlainText()
    daemon.calls.clear()
    assign(("DEL4080", 0), "Spotify.exe")
    app.tidy(True)  # saves first
    pump(5, until=lambda: ("arrange", True) in daemon.calls)
    names = [c[0] for c in daemon.calls]
    assert names.index("reload") < names.index("arrange"), names
    settle()

    # multiple layout presets: create, duplicate, rename, monitor layout override, key binding, tidy, delete
    app.dlg.answers["text"] = "Focus"
    app.new_preset()
    assert app.sel_preset == "Focus" and "Focus" in app.doc.list_presets()
    app.select_tile(("DEL4080", 0))
    app.mon_layout_box.setCurrentIndex(app.mon_layout_box.findData("{alt}"))
    app.apply_monitor_layout()
    assert app.doc.get_preset_layout("DEL4080", "Focus") == "{alt}"
    assert len([k for k in app.zone_monitors() if k[0] == "DEL4080"]) == 2
    assign(("DEL4080", 1), "Spotify.exe")
    assert app.doc.get_slot("DEL4080", "{alt}", 1, "Focus") == "Spotify.exe"
    app.dlg.answers["text"] = "Focus 2"
    app.duplicate_preset()
    assert app.sel_preset == "Focus 2" and app.doc.get_slot("DEL4080", "{alt}", 1, "Focus 2") == "Spotify.exe"
    app.dlg.answers["text"] = "Focus Renamed"
    app.rename_preset()
    assert app.sel_preset == "Focus Renamed"
    app.tabs.setCurrentIndex(0)
    app.select("G2")
    set_type("arrange")
    app.arrange_preset_box.setCurrentIndex(app.arrange_preset_box.findData("Focus Renamed"))
    assert app.doc.get_action("G2") == {"type": "arrange", "preset": "Focus Renamed"}
    app.keep_active_switch.click()
    assert app.doc.get_action("G2") == {"type": "arrange", "preset": "Focus Renamed",
                                        "keep_active_on_top": True}
    app.select("G1")
    app.select("G2")
    assert app.keep_active_switch.isChecked()
    app.keep_active_switch.click()
    assert app.doc.get_action("G2") == {"type": "arrange", "preset": "Focus Renamed"}
    app.tabs.setCurrentWidget(app.tab_layout)
    daemon.calls.clear()
    app.tidy(True)
    pump(5, until=lambda: ("arrange", True, "Focus Renamed") in daemon.calls)
    app.dlg.answers["yesno"] = True
    app.delete_preset()
    assert app.sel_preset == app.doc.default_preset_name()  # 'Default' unless renamed
    assert app.doc.get_action("G2") == {"type": "arrange"}
    app.preset_box.setCurrentIndex(app.preset_box.findData("Focus"))
    app.delete_preset()
    assert app.preset_ren_btn.isEnabled()
    assert app.preset_del_btn.isEnabled() == (len(app.doc.list_presets()) > 1)

    # rename the default layout, then delete it so the next profile becomes the main layout
    app.dlg.answers["text"] = "Main"
    app.rename_preset()
    assert app.sel_preset == "Main" and app.doc.default_preset_name() == "Main"
    assert app.preset_ren_btn.isEnabled()
    if len(app.doc.list_presets()) == 1:
        app.dlg.answers["text"] = "Second"
        app.new_preset()
        app.preset_box.setCurrentIndex(app.preset_box.findData("Main"))
    expected_next = app.doc.list_presets()[1]
    assert app.preset_del_btn.isEnabled()
    app.delete_preset()
    assert app.sel_preset == expected_next and app.doc.default_preset_name() == expected_next
    while len(app.doc.list_presets()) > 1:
        app.preset_box.setCurrentIndex(app.preset_box.count() - 1)
        app.delete_preset()
    assert not app.preset_del_btn.isEnabled() and app.preset_ren_btn.isEnabled()
    app.dlg.answers["text"] = gm.DEFAULT_PRESET
    app.rename_preset()
    assert app.sel_preset == gm.DEFAULT_PRESET
    settle()
    quiet("layout tab")

    # closing saves what is pending; what can't be saved is asked about first
    app.tabs.setCurrentIndex(0)
    app.select("G3")
    set_type("run")
    app.cmd_edit.setPlainText("")
    app.dlg.answers["yesno"] = False
    assert not app.close() and not app.closing and app.dlg.calls[-1][0] == "yesno"
    app.cmd_edit.setPlainText("calc.exe")

    # one health round trip through a worker thread
    pump(5, until=lambda: app.health_seen)
    assert app.health_seen, "no health result arrived"
    quiet("end")
    app.label_edit.setText("Closing")
    daemon.calls.clear()
    assert app.close() and app.closing
    assert disk()["keys"]["G3"]["label"] == "Closing" and ("reload",) in daemon.calls


def check_replace(gui, config: str) -> None:
    """--replace finds an editor by its config's window mark and closes it with WM_CLOSE."""
    from PySide6.QtWidgets import QWidget
    closed = []

    class Probe(QWidget):
        def closeEvent(self, event) -> None:
            closed.append(True)
            event.accept()

    probe = Probe()
    probe.setAttribute(Qt.WA_DontShowOnScreen)
    probe.show()
    gui._user32.SetPropW(int(probe.winId()), gui.instance_mark(config), 1)
    try:
        found = gui.editor_windows(config)
        assert found == [int(probe.winId())], found
        assert not gui.editor_windows(config + ".other"), "another config's editor must stay"
        gui._user32.PostMessageW(found[0], gui.WM_CLOSE, 0, 0)
        pump(3, until=lambda: closed)
        assert closed, "WM_CLOSE must reach the editor's closeEvent"
    finally:
        probe.deleteLater()
        pump(0.1)


def run(editor_class, config: str, settings: str | None, dispose) -> int:
    errors: list[str] = []
    previous = sys.excepthook

    def record(kind, value, trace):  # errors inside Qt callbacks must fail the run too
        errors.append("".join(traceback.format_exception(kind, value, trace)))

    sys.excepthook = record
    editor = None
    work = tempfile.mkdtemp(prefix="gkeys smoke ")
    try:
        copy_path = os.path.join(work, "config.json")
        shutil.copyfile(config, copy_path)
        daemon = FakeDaemon()
        editor = editor_class(copy_path, headless=True, settings_path=settings, client=daemon,
                              snapshot_provider=lambda _cfg: copy.deepcopy(SNAPSHOT))
        editor.setAttribute(Qt.WA_DontShowOnScreen)
        editor.show()
        exercise(editor, daemon)
        check_replace(sys.modules[editor_class.__module__], copy_path)
        assert not errors, "".join(errors)
    except Exception:  # noqa: BLE001
        print("".join(errors), file=sys.stderr)
        traceback.print_exc()
        return 1
    finally:
        if editor is not None:
            dispose(editor)
        sys.excepthook = previous
        shutil.rmtree(work, ignore_errors=True)
    print("smoke ok (no window shown, focus never taken)")
    return 0
