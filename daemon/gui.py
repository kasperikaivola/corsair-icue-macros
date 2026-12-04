"""G-key editor: labels, colors, triggers, actions and lighting effects for the K95's G-keys.

    pythonw gui.py [--config PATH] [--smoke]

All config logic lives in gui_model.py; the gui*.py files are the Qt front end. Network calls
to the daemon run on worker threads and come back through a queued signal.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import ctypes.wintypes as wt
import hashlib
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QKeySequence, QShortcut  # noqa: E402
from shiboken6 import delete  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import app_paths  # noqa: E402
import autostart  # noqa: E402
import gui_model as gm  # noqa: E402
from gui_dialogs import RealDialogs, StubAutostart, StubDialogs  # noqa: E402
from gui_widgets import (  # noqa: E402
    FlowLayout,
    KeyTile,
    LayoutView,
    SettingSpinBox,
    Swatch,
    Theme,
    ToggleSwitch,
    set_flag,
    set_text,
    set_titlebar_dark,
)

EDITOR_MUTEX = "GKeyLightsEditor"  # installer/setup.iss waits for this to go away
PREVIEW_MS = 3000
HEALTH_MS = 3000
SAVE_MS = 600  # edits are saved once they pause for this long
LABEL_COLUMN = 96  # keeps the key form and the action forms under it aligned
MINIMUM_SIZE = QSize(720, 480)  # compact floor; tabs wrap instead of scrolling sideways

ICUE_HINT = ("Pressing the G-key runs this directly. If an action is set anywhere for a key, "
             "the daemon takes it over from iCUE.")
APP_DEFAULT = "Everywhere else (default)"

STATE_TEXT = {
    "running": ("Running", "while a task or build is in progress (breathing)"),
    "success": ("Success", "task finished OK"),
    "failed": ("Failed", "task failed"),
    "active": ("Active", "for example a debug session is alive"),
}


# ---- small builders -----------------------------------------------------------


def label(text: str = "", role: str | None = None, wrap: bool = False) -> QLabel:
    w = QLabel(text)
    if role:
        w.setProperty("role", role)
    w.setWordWrap(wrap)
    return w


def button(text: str, slot) -> QPushButton:
    w = QPushButton(text)
    w.setAutoDefault(False)
    w.clicked.connect(lambda _checked=False: slot())
    return w


def line() -> QFrame:
    w = QFrame()
    w.setProperty("role", "line")
    return w


def row(*widgets, stretch: bool = False) -> QHBoxLayout:
    """Widgets side by side. A (widget, n) tuple gives that one the spare width."""
    layout = QHBoxLayout()
    layout.setSpacing(6)
    for w in widgets:
        if isinstance(w, tuple):
            layout.addWidget(*w)
        else:
            layout.addWidget(w)
    if stretch:
        layout.addStretch()
    return layout


def flow_row(*widgets) -> FlowLayout:
    """Widgets side by side that wrap onto extra lines when the pane is narrow."""
    layout = FlowLayout(spacing=6)
    for w in widgets:
        layout.addWidget(w)
    return layout


def pair(*widgets) -> QWidget:
    """Keep tightly coupled widgets (like a color swatch and its hex box) on the same line."""
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    for w in widgets:
        layout.addWidget(w)
    box.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    return box


def form() -> QGridLayout:
    grid = QGridLayout()
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(7)
    grid.setColumnMinimumWidth(0, LABEL_COLUMN)
    grid.setColumnStretch(1, 1)
    return grid


def scrollable(page: QWidget) -> QScrollArea:
    """A tab page that scrolls when the window is too small for it."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(page)
    area.viewport().setAutoFillBackground(False)
    page.setAutoFillBackground(False)
    return area


class _Replies(QObject):
    """Carries results from worker threads back to the window's thread."""

    ready = Signal(object, object)


class Editor(QWidget):
    def __init__(self, config_path: str, headless: bool = False,
                 settings_path: str | None = None, dialogs=None, snapshot_provider=None,
                 startup=None, client=None):
        super().__init__()
        self.config_path = os.path.abspath(config_path)
        self.smoke = headless  # headless: never show, raise or focus anything
        self.startup = startup or (StubAutostart() if headless else autostart.Autostart())
        self.doc: gm.ConfigDoc | None = None
        self.load_error = ""
        self.fixed_client = client  # smoke test: a stand-in for the daemon
        self.client = client or gm.DaemonClient()
        self.save_problem = ""  # why the pending edits aren't saved
        self.reloads = 0  # saves the daemon hasn't answered yet
        self.after_reload: list = []
        self.asking = False  # a question about saving is open
        self.picking = False  # the color chooser is open
        self.live = None  # (key, color) shown on the keyboard while picking
        self.live_next = None
        self.live_busy = False
        self.selected = "G1"
        self.sel_app: str | None = None
        self.loading = False
        self.closing = False
        self.invalid: dict[str, str] = {}
        self.daemon_level = "down"
        self.daemon_text = "Checking daemon..."
        self.daemon_elevated: bool | None = None
        self.health_inflight = False
        self.health_seen = False
        self.preview_key: str | None = None
        self.test_note = ""
        self.test_msg_is_result = False
        self.tidy_note = ""
        self.settings_path = settings_path
        self.settings = gm.load_settings(settings_path)
        self.theme = Theme(QApplication.instance())
        self.snapshot: gm.Snapshot | None = None
        self.snap_error = ""
        self.snap_loading = False
        self.sel_preset = gm.DEFAULT_PRESET
        self.sel_tile = None  # (monitor name, zone index)
        self.snapshot_provider = snapshot_provider or (
            (lambda _cfg: {"monitors": []}) if headless else gm.default_snapshot_provider)
        self.dlg = dialogs or (StubDialogs() if headless else RealDialogs(self))

        self._replies = _Replies()  # no parent: a late worker thread may still use it
        self._replies.ready.connect(self._deliver)
        self.preview_timer = QTimer(self, singleShot=True, interval=PREVIEW_MS)
        self.preview_timer.timeout.connect(self.end_preview)
        self.health_timer = QTimer(self, interval=HEALTH_MS)
        self.health_timer.timeout.connect(self.refresh_health)
        self.save_timer = QTimer(self, singleShot=True, interval=SAVE_MS)
        self.save_timer.timeout.connect(self.autosave)

        self.theme.apply("dark" if gm.dark_mode(self.settings) else "light")
        self.try_load()
        self.build()
        self.refresh_all()
        set_titlebar_dark(self, self.theme.dark)
        self.health_timer.start()
        self.refresh_health()
        self.refresh_snapshot()
        if self.load_error and not headless:
            QTimer.singleShot(200, lambda: self.dlg.error("Can't open the config",
                                                          self.load_error))

    # ---- loading --------------------------------------------------------------

    def try_load(self) -> None:
        try:
            self.doc = gm.ConfigDoc.load(self.config_path)
            self.load_error = ""
            self.client = self.fixed_client or self.doc.client()
        except gm.ConfigError as e:
            self.doc = None
            self.load_error = str(e)

    # ---- threading ------------------------------------------------------------

    def bg(self, fn, then=None) -> None:
        def work():
            try:
                result = fn()
            except Exception as e:  # noqa: BLE001
                result = gm.Reply(False, 0, None, f"{type(e).__name__}: {e}")
            try:
                self._replies.ready.emit(then, result)
            except RuntimeError:
                pass  # the window is already gone

        threading.Thread(target=work, daemon=True).start()

    def _deliver(self, then, result) -> None:
        if then and not self.closing:
            then(result)

    def refresh_health(self) -> None:
        if self.closing:
            return
        self.refresh_startup()
        if self.live:  # the daemon ends a preview that isn't repeated
            self.show_live(*self.live)
        if (self.doc and not self.picking and not self.asking and not self.doc.dirty
                and self.doc.disk_changed()):
            self.reload_from_disk("config.json changed on disk: reloaded.", quiet=True)
        if not self.health_inflight:
            self.health_inflight = True
            self.bg(self.client.health, self.on_health)

    def on_health(self, r: gm.Reply) -> None:
        self.health_inflight = False
        self.health_seen = True
        elevated = bool(r.data.get("elevated")) if r.ok and isinstance(r.data, dict) else None
        level, text = gm.describe_health(r)
        if (level, text, elevated) != (self.daemon_level, self.daemon_text, self.daemon_elevated):
            self.daemon_level, self.daemon_text, self.daemon_elevated = level, text, elevated
            self.update_state()

    # ---- building the UI ------------------------------------------------------

    def build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        main = QHBoxLayout()
        main.setContentsMargins(12, 10, 12, 12)
        main.setSpacing(12)
        outer.addLayout(main, 1)
        main.addLayout(self.build_grid())
        self.tabs = QTabWidget()
        self.tabs.setMinimumWidth(340)
        self.tab_key = scrollable(self.build_key_tab())
        self.tab_fx = scrollable(self.build_effects_tab())
        self.tab_layout = scrollable(self.build_layout_tab())
        self.tab_settings = scrollable(self.build_settings_tab())
        self.tabs.addTab(self.tab_key, "Key")
        self.tabs.addTab(self.tab_fx, "Status effects")
        self.tabs.addTab(self.tab_layout, "Window layout")
        self.tabs.addTab(self.tab_settings, "Settings")
        main.addWidget(self.tabs, 1)
        outer.addWidget(line())
        outer.addLayout(self.build_status())
        QShortcut(QKeySequence("Ctrl+S"), self, activated=self.save_now)
        QShortcut(QKeySequence("Ctrl+Z"), self, activated=self.undo)  # text fields keep theirs
        QShortcut(QKeySequence(Qt.Key_Delete), self, activated=self._on_delete_shortcut)
        self.setMinimumSize(MINIMUM_SIZE)
        # opens wide enough for the monitor map, but never larger than the screen
        self.resize(QSize(1360, 900).boundedTo(self.screen().availableSize() - QSize(40, 60))
                    .expandedTo(MINIMUM_SIZE))

    # -- left: keyboard grid
    def build_grid(self) -> QVBoxLayout:
        column = QVBoxLayout()
        column.setSpacing(8)
        box = QGroupBox("G-keys (drag to swap)")
        grid = QGridLayout(box)
        grid.setSpacing(4)
        self.cells: dict[str, KeyTile] = {}
        for name in gm.KEY_NAMES:
            tile = KeyTile(self.theme, name)
            tile.clicked.connect(lambda _c=False, n=name: self.select(n, focus=True))
            tile.step.connect(lambda dr, dc, n=name: self.move_key(n, dr, dc))
            tile.jump.connect(lambda number: self.select(f"G{number}", focus=True))
            tile.dropped.connect(lambda source, n=name: self.swap_keys(source, n))
            tile.remove_requested.connect(self.remove_macro)
            grid.addWidget(tile, gm.key_row(name), gm.key_col(name))
            self.cells[name] = tile
        column.addWidget(box, 0)

        self.row_btn = button("Apply color to row", self.apply_row)
        column.addWidget(self.row_btn)
        column.addStretch(1)  # keep tiles compact instead of stretching vertically on tall windows
        return column

    def move_key(self, name: str, dr: int, dc: int) -> None:
        r = min(5, max(0, gm.key_row(name) + dr))
        c = min(gm.COLUMNS - 1, max(0, gm.key_col(name) + dc))
        self.select(f"G{r * gm.COLUMNS + c + 1}", focus=True)

    # -- Key tab
    def build_key_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.key_title = label("", "title", wrap=True)
        self.problem_lbl = label("", "err", wrap=True)
        layout.addWidget(self.key_title)
        layout.addWidget(self.problem_lbl)

        top = form()
        top.addWidget(label("Label", wrap=True), 0, 0)
        self.label_edit = QLineEdit()
        self.label_edit.textChanged.connect(lambda _t: self.on_label())
        top.addWidget(self.label_edit, 0, 1)

        top.addWidget(label("Resting color", wrap=True), 1, 0)
        self.swatch = Swatch(self.theme)
        self.swatch.clicked.connect(lambda _c=False: self.choose_key_color())
        self.hex_edit = QLineEdit()
        self.hex_edit.setPlaceholderText("#rrggbb")
        self.hex_edit.setFixedWidth(88)
        self.hex_edit.textChanged.connect(lambda _t: self.on_hex())
        top.addLayout(flow_row(pair(self.swatch, self.hex_edit),
                               button("Choose...", self.choose_key_color),
                               button("Use iCUE color", lambda: self.hex_edit.setText(""))),
                      1, 1)
        self.color_note = label("", "muted", wrap=True)
        top.addWidget(self.color_note, 2, 1)

        top.addWidget(label("Extra keyboard shortcut (optional)", wrap=True), 3, 0)
        self.trigger_edit = QLineEdit()
        self.trigger_edit.setToolTip("Optional: an extra keyboard shortcut that runs the same "
                                     "action.")
        self.trigger_edit.textChanged.connect(lambda _t: self.on_trigger())
        self.trigger_edit.editingFinished.connect(
            lambda: self.normalize_combo_field(self.trigger_edit))
        top.addLayout(flow_row(self.trigger_edit, button("Record...", self.record_trigger)), 3, 1)
        self.trigger_note = label("", "muted", wrap=True)
        top.addWidget(self.trigger_note, 4, 1)
        layout.addLayout(top)
        layout.addWidget(label(ICUE_HINT, "muted", wrap=True))
        layout.addWidget(line())

        actions = form()
        actions.addWidget(label("When the focused app is", wrap=True), 0, 0)
        self.app_box = QComboBox()
        self.app_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.app_box.setMinimumContentsLength(8)
        self.app_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.app_box.currentIndexChanged.connect(lambda _i: self.on_app_selected())
        self.app_add_btn = button("Add app...", self.add_app)
        self.app_remove_btn = button("Remove app", self.remove_app)
        actions.addLayout(flow_row(self.app_box, self.app_add_btn, self.app_remove_btn), 0, 1)
        actions.addWidget(label("Action", wrap=True), 1, 0)
        self.type_box = QComboBox()
        self.type_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.type_box.setMinimumContentsLength(10)
        for t in gm.ACTION_TYPES:
            self.type_box.addItem(gm.ACTION_LABELS[t], t)
        self.type_box.currentIndexChanged.connect(lambda _i: self.on_type_selected())
        actions.addWidget(self.type_box, 1, 1)
        layout.addLayout(actions)
        layout.addWidget(self.build_action_pages())
        layout.addWidget(line())

        self.test_btn = button("Test macro", self.test_macro)
        self.remove_btn = button("Remove macro", self.remove_macro)
        layout.addLayout(flow_row(self.test_btn, self.remove_btn))
        self.test_msg = label("", "muted", wrap=True)
        layout.addWidget(self.test_msg)
        layout.addStretch()
        return page

    def build_action_pages(self) -> QWidget:
        area = QWidget()
        pages = QVBoxLayout(area)
        pages.setContentsMargins(0, 0, 0, 0)
        self.action_pages: dict[str, QWidget] = {}

        def page(kind: str) -> QGridLayout:
            w = QWidget()
            grid = form()
            grid.setContentsMargins(0, 0, 0, 0)
            w.setLayout(grid)
            pages.addWidget(w)
            self.action_pages[kind] = w
            return grid

        for kind in gm.ACTION_TYPES:
            grid = page(kind)
            if kind == "none":
                grid.addWidget(label("The key does nothing here (when the daemon has taken it "
                                     "over from iCUE).", "muted", wrap=True), 0, 0, 1, 2)
            elif kind == "arrange":
                grid.addWidget(label("Layout preset", wrap=True), 0, 0)
                self.arrange_preset_box = QComboBox()
                self.arrange_preset_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                self.arrange_preset_box.setMinimumContentsLength(10)
                self.arrange_preset_box.currentIndexChanged.connect(lambda _i: self.on_action())
                grid.addWidget(self.arrange_preset_box, 0, 1)
                grid.addWidget(label("Tidies every window so all are visible, moving as few as "
                                     "possible. Presets and tile assignments are edited on the "
                                     "Window layout tab.", "muted", wrap=True), 1, 1)
            elif kind == "snap":
                grid.addWidget(label("Direction", wrap=True), 0, 0)
                self.snap_box = QComboBox()
                self.snap_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                self.snap_box.setMinimumContentsLength(10)
                for direction in gm.macros.SNAP_DIRECTIONS:
                    self.snap_box.addItem(gm.SNAP_LABELS[direction], direction)
                self.snap_box.currentIndexChanged.connect(lambda _i: self.on_action())
                grid.addWidget(self.snap_box, 0, 1)
                grid.addWidget(label(
                    "Moves the focused window to the next grid position, exactly like Win+arrow. "
                    "With FancyZones' \"Override Windows Snap\" on, those are the tiles on its "
                    "screen (Up and Down also need \"move windows based on position\"); "
                    "otherwise Windows snaps it.", "muted", wrap=True), 1, 1)
            elif kind == "keys":
                grid.addWidget(label("Send keys", wrap=True), 0, 0)
                self.keys_edit = QLineEdit()
                self.keys_edit.textChanged.connect(lambda _t: self.on_action())
                self.keys_edit.editingFinished.connect(
                    lambda: self.normalize_combo_field(self.keys_edit))
                grid.addLayout(flow_row(self.keys_edit, button("Record...", self.record_keys)), 0, 1)
                grid.addWidget(label(
                    "Sent to whichever window has focus. For example win+ctrl+alt+1 or "
                    "ctrl+shift+m. Media keys by name: " + ", ".join(gm.MEDIA_KEY_NAMES)
                    + ". Windows may not let the recorder see every combo (Win+L, Ctrl+Alt+Del); "
                    "type those.", "muted", wrap=True), 1, 1)
            elif kind == "powertoys":
                grid.addWidget(label("PowerToys tool", wrap=True), 0, 0)
                self.pt_box = QComboBox()
                self.pt_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                self.pt_box.setMinimumContentsLength(10)
                for tid, lbl, _kind, _target in gm.POWERTOYS_TOOLS:
                    self.pt_box.addItem(lbl, tid)
                self.pt_box.currentIndexChanged.connect(lambda _i: self.on_action())
                grid.addWidget(self.pt_box, 0, 1)
                grid.addWidget(label(
                    "Triggers the PowerToys utility directly (PowerToys must be running with "
                    "that utility enabled). Works even when PowerToys runs as administrator.",
                    "muted", wrap=True), 1, 1)
            elif kind == "open":
                grid.addWidget(label("Open", wrap=True), 0, 0)
                self.target_edit = QLineEdit()
                self.target_edit.textChanged.connect(lambda _t: self.on_action())
                grid.addLayout(flow_row(self.target_edit,
                                        button("File...", self.browse_target_file),
                                        button("Folder...", self.browse_target_dir)), 0, 1)
                grid.addWidget(label("A web address (https://...), a file or folder, or an app. "
                                     "%VARIABLES% are expanded.", "muted", wrap=True), 1, 1)
            elif kind == "run":
                grid.addWidget(label("Command", wrap=True), 0, 0, Qt.AlignTop)
                self.cmd_edit = QPlainTextEdit()
                self.cmd_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
                self.cmd_edit.setTabChangesFocus(True)
                self.cmd_edit.setFixedHeight(96)
                self.cmd_edit.textChanged.connect(self.on_action)
                grid.addLayout(flow_row(self.cmd_edit, button("Program...", self.browse_program)),
                               0, 1)
                grid.addWidget(label("One argument per line: the first line is the program, each "
                                     "further line one argument (no quoting needed). Runs "
                                     "without a shell.", "muted", wrap=True), 1, 1)
                grid.addWidget(label("Start in", wrap=True), 2, 0)
                self.cwd_edit = QLineEdit()
                self.cwd_edit.setPlaceholderText("Optional working folder")
                self.cwd_edit.textChanged.connect(lambda _t: self.on_action())
                grid.addLayout(flow_row(self.cwd_edit, button("Folder...", self.browse_cwd)), 2, 1)
        self.show_action_page("none")
        return area

    def show_action_page(self, kind: str) -> None:
        """Show one action form; hidden ones take no space."""
        for name, w in self.action_pages.items():
            w.setVisible(name == kind)

    # -- Effects tab
    def build_effects_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.fx_target = label("", "muted", wrap=True)
        layout.addWidget(self.fx_target)

        colors = QGroupBox("State colors")
        grid = QGridLayout(colors)
        grid.setHorizontalSpacing(14)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 2)
        self.state_edits: dict[str, QLineEdit] = {}
        self.state_swatches: dict[str, Swatch] = {}
        self.state_msgs: dict[str, QLabel] = {}
        for i, st in enumerate(gm.COLOR_STATES):
            name, description = STATE_TEXT[st]
            about = QVBoxLayout()
            about.setSpacing(0)
            about.addWidget(label(name, "heading", wrap=True))
            about.addWidget(label(description, "small", wrap=True))
            grid.addLayout(about, 2 * i, 0)
            swatch = Swatch(self.theme)
            swatch.clicked.connect(lambda _c=False, s=st: self.choose_state_color(s))
            edit = QLineEdit()
            edit.setFixedWidth(88)
            edit.textChanged.connect(lambda _t, s=st: self.on_state_color(s))
            grid.addLayout(flow_row(pair(swatch, edit),
                                    button("Choose...", lambda s=st: self.choose_state_color(s)),
                                    button("Preview on key", lambda s=st: self.preview_state(s))),
                           2 * i, 1)
            message = label("", "err", wrap=True)
            grid.addWidget(message, 2 * i + 1, 1)
            self.state_edits[st], self.state_swatches[st] = edit, swatch
            self.state_msgs[st] = message
        layout.addWidget(colors)

        timing = QGroupBox("Timing and effects")
        grid = QGridLayout(timing)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(1)
        grid.setColumnStretch(2, 1)
        self.setting_spins: dict[str, SettingSpinBox] = {}
        self.setting_msgs: dict[str, QLabel] = {}
        for i, s in enumerate(gm.SETTINGS):
            grid.addWidget(label(s.label, wrap=True), 2 * i, 0)
            spin = SettingSpinBox(s.lo, s.hi, s.kind == "int")
            spin.valueChanged.connect(lambda _v, n=s.name: self.on_setting(n))
            grid.addWidget(spin, 2 * i, 1)
            grid.addWidget(label(s.unit, "muted", wrap=True), 2 * i, 2)
            message = label("", "err", wrap=True)
            grid.addWidget(message, 2 * i, 3)
            hint = label(s.hint, "small", wrap=True)
            hint.setContentsMargins(0, 0, 0, 5)
            grid.addWidget(hint, 2 * i + 1, 0, 1, 4)
            self.setting_spins[s.name], self.setting_msgs[s.name] = spin, message
        layout.addWidget(timing)
        layout.addWidget(label("Previews use the daemon's currently saved timing and the colors "
                               "shown above. After a preview the key returns to normal by "
                               "itself.", "muted", wrap=True))
        layout.addStretch()
        return page

    # -- Window layout tab
    def build_layout_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        layout.addWidget(label(
            "Give a FancyZones tile a priority program: when you tidy, that program's windows "
            "always go to its tile, even if they are visible somewhere else. Click a tile (or "
            "use the arrow keys and Tab), then choose the program. Drag a tile onto another to "
            "swap their programs (hold Ctrl to copy). Scroll to zoom the map. "
            "A low-priority tile still gets its program, but when every tile is taken, another "
            "window goes on top of it.",
            "muted", wrap=True))
        self.preset_box = QComboBox()
        self.preset_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.preset_box.setMinimumContentsLength(10)
        self.preset_box.currentIndexChanged.connect(lambda _i: self.on_preset_selected())
        self.preset_new_btn = button("New...", self.new_preset)
        self.preset_dup_btn = button("Duplicate...", self.duplicate_preset)
        self.preset_ren_btn = button("Rename...", self.rename_preset)
        self.preset_del_btn = button("Delete", self.delete_preset)
        layout.addLayout(flow_row(label("Preset"), self.preset_box,
                                  self.preset_new_btn, self.preset_dup_btn,
                                  self.preset_ren_btn, self.preset_del_btn))
        self.view = LayoutView(self.theme, self.select_tile, self.move_tile, self.step_tile,
                               self.on_view_focus, self.drop_tile)
        layout.addWidget(self.view, 1)

        box = QGroupBox("Selected tile")
        inner = QVBoxLayout(box)
        self.tile_info = label("No tile selected.", wrap=True)
        inner.addWidget(self.tile_info)
        self.mon_layout_lbl = label("Monitor layout")
        self.mon_layout_box = QComboBox()
        self.mon_layout_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mon_layout_box.setMinimumContentsLength(10)
        self.mon_layout_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.mon_layout_box.activated.connect(lambda _i: self.apply_monitor_layout())
        inner.addLayout(flow_row(self.mon_layout_lbl, self.mon_layout_box))
        self.prog_box = QComboBox()
        self.prog_box.setEditable(True)
        self.prog_box.setInsertPolicy(QComboBox.NoInsert)
        self.prog_box.setCompleter(None)  # keep exactly what is typed
        self.prog_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.prog_box.setMinimumContentsLength(6)
        self.prog_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.prog_box.activated.connect(lambda _i: self.apply_program())
        self.prog_box.lineEdit().editingFinished.connect(self.apply_program)
        self.prog_browse = button("Browse...", self.browse_slot_program)
        self.tile_clear_btn = button("Clear tile", self.clear_tile)
        self.mon_clear_btn = button("Clear monitor", self.clear_monitor)
        inner.addLayout(flow_row(label("Priority program"), self.prog_box, self.prog_browse))
        self.slot_prio_lbl = label("Priority")
        self.slot_prio_box = QComboBox()
        self.slot_prio_box.addItem("Normal", "normal")
        self.slot_prio_box.addItem("Low (other windows may cover it)", "low")
        self.slot_prio_box.setToolTip(
            "Normal: nothing covers this tile's program.\n"
            "Low: the program still goes to this tile, but when every tile is taken, "
            "another window goes on top of it.")
        self.slot_prio_box.activated.connect(lambda _i: self.apply_slot_priority())
        inner.addLayout(flow_row(self.slot_prio_lbl, self.slot_prio_box))
        inner.addLayout(flow_row(self.tile_clear_btn, self.mon_clear_btn))
        self.tile_usage = label("", "muted", wrap=True)
        inner.addWidget(self.tile_usage)
        layout.addWidget(box)

        self.refresh_btn = button("Refresh", self.refresh_snapshot)
        self.preview_tidy_btn = button("Preview tidy", lambda: self.tidy(True))
        self.tidy_btn = button("Tidy now", lambda: self.tidy(False))
        layout.addLayout(flow_row(self.refresh_btn, self.preview_tidy_btn, self.tidy_btn))
        self.layout_msg = label("", "muted", wrap=True)
        layout.addWidget(self.layout_msg)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        self.result.setFixedHeight(86)
        self.result.setPlaceholderText("What a tidy moves is listed here.")
        layout.addWidget(self.result)
        self.layout_problem = label("", "err", wrap=True)
        layout.addWidget(self.layout_problem)
        return page

    # -- Settings tab
    def build_settings_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        perms = QGroupBox("Permissions")
        p_layout = QVBoxLayout(perms)
        p_layout.setSpacing(6)
        self.admin_switch = ToggleSwitch(self.theme, "Run daemon as administrator")
        self.admin_switch.clicked.connect(self.on_run_as_admin)
        p_layout.addWidget(self.admin_switch)
        p_layout.addWidget(label(
            "Lets keystrokes and window tidying act on elevated apps (such as PowerToys when "
            "running as administrator). Prompts for UAC permission when the daemon starts.",
            "muted", wrap=True))
        self.admin_status = label("", "muted", wrap=True)
        p_layout.addWidget(self.admin_status)
        self.restart_daemon_btn = button("Restart daemon", self.restart_daemon)
        p_layout.addLayout(flow_row(self.restart_daemon_btn))
        layout.addWidget(perms)

        cfg = QGroupBox("Config file")
        c_layout = QVBoxLayout(cfg)
        c_layout.setSpacing(6)
        self.config_path_edit = QLineEdit(self.config_path)
        self.config_path_edit.setReadOnly(True)
        c_layout.addWidget(self.config_path_edit)
        c_layout.addLayout(flow_row(
            button("Open config file", self.open_config_file),
            button("Open folder", self.open_config_folder),
            button("Reload from disk", self.reload_from_disk),
        ))
        layout.addWidget(cfg)
        layout.addStretch()
        return page

    # -- bottom bar
    def build_status(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setContentsMargins(14, 8, 12, 8)
        bar.setSpacing(14)
        self.dot = QLabel("●")
        bar.addWidget(self.dot)
        middle = QVBoxLayout()
        middle.setSpacing(0)
        self.daemon_lbl = label("", wrap=True)
        self.msg_lbl = label("", "muted", wrap=True)
        for w in (self.daemon_lbl, self.msg_lbl):  # long messages wrap, not widen
            w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            middle.addWidget(w)
        bar.addLayout(middle, 1)
        self.saved_lbl = label("", "muted")
        bar.addWidget(self.saved_lbl)
        self.startup_switch = ToggleSwitch(self.theme, "Start with Windows")
        self.startup_switch.setToolTip("Start the background daemon when you sign in. Takes "
                                       "effect at once.")
        self.startup_switch.clicked.connect(self.set_startup)
        bar.addWidget(self.startup_switch)
        self.dark_switch = ToggleSwitch(self.theme, "Dark mode")
        self.dark_switch.setToolTip("Switch between dark and light.")
        self.dark_switch.setChecked(self.theme.dark)
        self.dark_switch.clicked.connect(self.set_dark)
        bar.addWidget(self.dark_switch)
        self.undo_btn = button("Undo", self.undo)
        bar.addWidget(self.undo_btn)
        self.refresh_startup()
        return bar

    # -- start with Windows (applies at once; it is not part of config.json)
    def refresh_startup(self) -> None:
        """Show what Windows will really do; it can be changed outside this window."""
        try:
            self.startup_switch.setChecked(self.startup.is_enabled())
        except OSError:
            self.startup_switch.setChecked(False)

    def set_startup(self, on: bool) -> None:
        try:
            self.startup.set(on)
        except OSError as e:
            self.dlg.error("Start with Windows", f"Couldn't change it.\n\n{e}")
        else:
            self.set_message("The daemon will start when you sign in to Windows." if on
                             else "The daemon will no longer start with Windows.", "ok")
        self.refresh_startup()

    def set_dark(self, on: bool) -> None:
        self.theme.apply("dark" if on else "light")
        self.dark_switch.setChecked(bool(on))
        self.settings["dark_mode"] = bool(on)
        gm.save_settings(self.settings_path, self.settings)  # False (ignored) if not writable
        set_titlebar_dark(self, self.theme.dark)
        self.refresh_cells()
        self.update_swatches()
        self.update_state()
        self.update()

    # ---- refreshing -----------------------------------------------------------

    def refresh_all(self) -> None:
        self.fill_presets()
        self.refresh_cells()
        self.load_key()
        self.load_effects()
        self.update_state()
        self.set_editable(self.doc is not None)
        self.draw_layout()
        self.load_tile_editor()

    def set_editable(self, on: bool) -> None:
        for w in (self.tab_key, self.tab_fx):
            w.setEnabled(on)
        self.admin_switch.setEnabled(on)
        for w in (self.preset_box, self.preset_new_btn, self.preset_dup_btn):
            w.setEnabled(on)

    def refresh_cells(self) -> None:
        dup = self.doc.duplicate_triggers() if self.doc else {}
        broken = {p.split(":")[0].split(" ")[0] for p in self.doc.validate()} if self.doc else set()
        for name, tile in self.cells.items():
            s = self.doc.key_summary(name) if self.doc else {
                "label": "", "color": None, "trigger": "", "action": {"type": "none"},
                "apps": []}
            color = s["color"]
            default_name = self.doc.default_preset_name() if self.doc else gm.DEFAULT_PRESET
            summary = gm.action_summary(s["action"], default_name)
            apps = len(s["apps"])
            if apps:
                summary = (summary + " " if summary else "") + (
                    f"(+{apps} app{'s' if apps > 1 else ''})")
            title = name + (" !" if name in broken or name in dup else "")
            tile.show_data(
                title=title, label=s["label"], trigger=s["trigger"], summary=summary,
                fill=gm.color_hex(color) if color else None,
                text_color=gm.text_color_for(color) if color else None,
                tag="duplicate trigger" if name in dup else "needs fixing" if name in broken
                else "" if color else "iCUE color",
                strong_tag=name in broken or name in dup, selected=name == self.selected)
            tile.setToolTip("\n".join(x for x in (s["label"], s["trigger"], summary) if x))

    def set_message(self, text: str, level: str = "muted") -> None:
        set_text(self.msg_lbl, text, level)

    def update_state(self) -> None:
        """Buttons, status bar and title: everything that depends on daemon or unsaved state."""
        doc = self.doc
        dirty = bool(doc and doc.dirty)
        up = self.daemon_level != "down"
        self.setWindowTitle(f"G-key editor - {os.path.basename(self.config_path)}")
        dot = {"ok": "dot_ok", "warn": "dot_warn", "down": "dot_down"}[self.daemon_level]
        self.dot.setStyleSheet(f"color: {self.theme.p[dot]}; font-size: 14pt;")
        self.daemon_lbl.setText(self.daemon_text)
        if not doc:
            set_text(self.saved_lbl, "")
        elif dirty and self.save_problem:
            set_text(self.saved_lbl, "● Not saved", "warn")
        else:
            set_text(self.saved_lbl, "Saving..." if dirty else "✓ Saved", "muted")
        self.saved_lbl.setToolTip(self.save_problem if dirty else
                                  "Changes are saved as you make them.")
        if self.load_error:
            self.set_message("Config not loaded: " + self.load_error.splitlines()[0], "err")

        self.undo_btn.setEnabled(doc is None or doc.can_undo)
        self.undo_btn.setText("Undo" if doc else "Retry loading")
        self.undo_btn.setToolTip("Take back the last change (Ctrl+Z)." if doc else "")
        has_action = bool(doc) and doc.get_action(self.selected, self.sel_app)["type"] != "none"
        has_key = bool(doc) and (not doc.is_key_clear(self.selected)
                                 or any(k.startswith("key.") for k in self.invalid))
        self.app_remove_btn.setEnabled(bool(doc and self.sel_app))
        self.remove_btn.setEnabled(has_key)
        self.remove_btn.setToolTip(
            f"Remove {self.selected}'s macro, shortcut and label, and turn its RGB off (Delete)."
            if has_key else "Nothing configured on this key.")
        self.test_btn.setEnabled(bool(doc) and up and has_action)
        if not doc:
            note = ""
        elif not has_action:
            note = "Nothing to test here: no action is set."
        elif not up:
            note = "The daemon isn't running."
        else:
            note = ""
        self.test_note = note
        self.test_btn.setToolTip(note)
        if not self.test_msg_is_result:
            set_text(self.test_msg, note, "muted")
        can_tidy = bool(doc) and up
        self.tidy_note = "" if can_tidy or not doc else "The daemon isn't running."
        for w in (self.preview_tidy_btn, self.tidy_btn):
            w.setEnabled(can_tidy)
            w.setToolTip(self.tidy_note)
        self.row_btn.setEnabled(bool(doc))
        want_admin = bool(doc and doc.get_setting("run_as_admin"))
        if self.daemon_level == "down":
            set_text(self.admin_status, "Daemon is not currently running.", "muted")
            self.restart_daemon_btn.setText("Start daemon")
        elif self.daemon_elevated is not None and self.daemon_elevated != want_admin:
            set_text(self.admin_status,
                     "Daemon is running without admin rights; restart it to elevate." if want_admin
                     else "Daemon is running as administrator; restart it to drop admin rights.",
                     "warn")
            self.restart_daemon_btn.setText("Restart daemon")
        else:
            set_text(self.admin_status,
                     "Daemon is running as administrator." if self.daemon_elevated
                     else "Daemon is running with standard permissions.", "muted")
            self.restart_daemon_btn.setText("Restart daemon")
        self.restart_daemon_btn.setEnabled(not self.smoke)
        self.update_layout_controls()

    def after_edit(self) -> None:
        self.draw_layout()
        self.refresh_cells()
        self.update_problems()
        self.test_msg_is_result = False
        if self.doc and self.doc.dirty:
            self.save_problem = ""
            self.save_timer.start()  # restarts while edits keep coming
        self.update_state()

    def update_problems(self) -> None:
        if not self.doc:
            return
        name = self.selected
        found = self.doc.validate()
        probs = [p for p in found if p.startswith(name + ":") and "already used by" not in p]
        probs += list(self.invalid.values())
        dup = self.doc.duplicate_triggers().get(name)
        bad_trigger = bool(dup) or any(p.startswith(f"{name}: trigger") for p in found)
        set_flag(self.trigger_edit, "invalid", bad_trigger)
        slots = [p for p in found if p.startswith("arrange.")]
        set_text(self.layout_problem,
                 ("Fix before saving:\n- " + "\n- ".join(slots)) if slots else "")
        set_text(self.problem_lbl,
                 ("Fix before saving:\n- " + "\n- ".join(probs)) if probs else "")
        trigger = (self.doc.get_key(name).get("trigger") or "").strip()
        if dup:
            set_text(self.trigger_note, f"Same trigger as {', '.join(dup)}. Each key needs its "
                                        "own combination.", "err")
        elif trigger and not self.doc.has_any_action(name):
            set_text(self.trigger_note, "Needs an action: the daemon only listens for the "
                                        "shortcut on keys that have one.", "muted")
        else:
            set_text(self.trigger_note, "", "muted")

    # ---- selection ------------------------------------------------------------

    def select(self, name: str, focus: bool = False) -> None:
        if self.doc is None:
            return
        changed = name != self.selected
        self.selected = name
        if changed:
            self.invalid = {k: v for k, v in self.invalid.items() if not k.startswith("key.")}
            self.test_msg_is_result = False
            self.sel_app = None
        self.refresh_cells()
        if changed:
            self.load_key()
        self.update_state()
        if focus and not self.smoke:
            self.cells[name].setFocus(Qt.OtherFocusReason if self.focusWidget() in
                                      self.cells.values() else Qt.MouseFocusReason)

    def load_key(self) -> None:
        name = self.selected
        r, c = gm.key_row(name) + 1, gm.key_col(name) + 1
        self.key_title.setText(f"{name}   (row {r}, column {c})")
        first, last = gm.row_keys(name)[0], gm.row_keys(name)[-1]
        self.row_btn.setText(f"Apply {name}'s color to {first}-{last}")
        self.row_btn.setToolTip(f"Copies this key's resting color (or 'iCUE color') onto "
                                f"the other keys in row {r}.")
        self.fx_target.setText(f"Previews light up {name}. Changes apply to all keys.")
        if not self.doc:
            for w in (self.problem_lbl, self.color_note, self.trigger_note):
                set_text(w, "")
            return
        e = self.doc.get_key(name)
        s = self.doc.key_summary(name)
        self.loading = True
        try:
            self.label_edit.setText(e.get("label") or "")
            self.hex_edit.setText(gm.color_hex(s["color"]) if s["color"] else "")
            self.trigger_edit.setText(e.get("trigger") or "")
            self.fill_apps()
            self.fill_action()
            set_flag(self.hex_edit, "invalid", False)
            self.update_swatches()
        finally:
            self.loading = False
        self.update_problems()

    def fill_apps(self) -> None:
        """Refresh the app selector (call with self.loading set)."""
        apps = self.doc.get_apps(self.selected)
        if self.sel_app not in apps:
            self.sel_app = None
        self.app_box.clear()
        self.app_box.addItem(APP_DEFAULT, None)
        for app in apps:
            self.app_box.addItem(app, app)
        self.app_box.setCurrentIndex(
            0 if self.sel_app is None else self.app_box.findData(self.sel_app))

    def fill_arrange_presets(self, current: str | None = None) -> None:
        """Refresh the preset dropdown on the 'arrange' action page (call with self.loading set)."""
        default_name = self.doc.default_preset_name() if self.doc else gm.DEFAULT_PRESET
        self.arrange_preset_box.clear()
        self.arrange_preset_box.addItem(f"{default_name} (main layout)", None)
        presets = self.doc.list_presets()[1:] if self.doc else []
        for p in presets:
            self.arrange_preset_box.addItem(p, p)
        if current and current != default_name and current not in presets:
            self.arrange_preset_box.addItem(f"{current} (missing)", current)
        idx = self.arrange_preset_box.findData(
            None if not current or current == default_name else current)
        self.arrange_preset_box.setCurrentIndex(max(0, idx))

    def fill_action(self) -> None:
        """Load the action widgets from the selected scope (call with self.loading set)."""
        a = self.doc.get_action(self.selected, self.sel_app)
        t = a["type"] if a["type"] in gm.ACTION_LABELS else "none"
        self.type_box.setCurrentIndex(self.type_box.findData(t))

        def value(name: str) -> str:
            return a[name] if isinstance(a.get(name), str) else ""

        self.fill_arrange_presets(value("preset") or None)
        self.snap_box.setCurrentIndex(max(0, self.snap_box.findData(value("direction"))))
        self.keys_edit.setText(value("keys"))
        self.pt_box.setCurrentIndex(max(0, self.pt_box.findData(value("tool"))))
        self.target_edit.setText(value("target"))
        cmd = a.get("command")
        self.cmd_edit.setPlainText("\n".join(str(x) for x in cmd) if isinstance(cmd, list) else "")
        self.cwd_edit.setText(value("cwd"))
        self.show_action_page(t)

    def on_app_selected(self) -> None:
        if self.loading or not self.doc:
            return
        self.sel_app = self.app_box.currentData()
        self.loading = True
        try:
            self.fill_action()
        finally:
            self.loading = False
        self.test_msg_is_result = False
        self.update_state()

    def add_app(self) -> None:
        if not self.doc:
            return
        text = gm.SUGGESTED_APP
        while True:
            text = self.dlg.text(
                "Add app", "Program file name (as shown in Task Manager > Details).\n"
                "The key will do something different while this app has focus.", text)
            if text is None:
                return
            try:
                app = self.doc.add_app(self.selected, text)
            except (ValueError, gm.ConfigError) as e:
                self.dlg.error("Add app", str(e))
                continue
            break
        self.sel_app = app
        self._reload_actions()

    def remove_app(self) -> None:
        if not self.doc or not self.sel_app:
            return
        if not self.dlg.yesno("Remove app", f"Remove {self.sel_app} from {self.selected}? "
                                            "Its action is deleted."):
            return
        self.doc.remove_app(self.selected, self.sel_app)
        self.sel_app = None
        self._reload_actions()

    def _reload_actions(self) -> None:
        self.loading = True
        try:
            self.fill_apps()
            self.fill_action()
        finally:
            self.loading = False
        self.after_edit()

    def update_swatches(self) -> None:
        color = self.doc.key_color(self.selected) if self.doc else None
        self.swatch.show_color(gm.color_hex(color) if color else None, "iCUE")
        if self.invalid.get("key.color"):
            set_text(self.color_note, self.invalid["key.color"], "err")
        else:
            set_text(self.color_note,
                     "" if color else "No color set: the key shows the iCUE profile's color.",
                     "muted")
        for st, swatch in self.state_swatches.items():
            if self.doc:
                swatch.show_color(gm.color_hex(self.doc.get_state_color(st)))

    # ---- key edits ------------------------------------------------------------

    def edit(self, **changes) -> None:
        if self.loading or not self.doc:
            return
        try:
            self.doc.update_key(self.selected, **changes)
        except (gm.ConfigError, KeyError) as e:
            self.dlg.error("Can't edit", str(e))
            return
        self.after_edit()

    def on_label(self) -> None:
        self.edit(label=self.label_edit.text())

    def on_hex(self) -> None:
        if self.loading or not self.doc:
            return
        try:
            color = gm.parse_color(self.hex_edit.text())
        except ValueError as e:
            self.invalid["key.color"] = f"Color: {e}"
            set_flag(self.hex_edit, "invalid", True)
            self.update_swatches()
            self.after_edit()
            return
        self.invalid.pop("key.color", None)
        set_flag(self.hex_edit, "invalid", False)
        self.edit(color=color)
        self.update_swatches()

    def choose_key_color(self) -> None:
        if not self.doc:
            return
        cur = self.doc.key_color(self.selected)
        self.pick_color(f"{self.selected} resting color",
                        gm.color_hex(cur) if cur else "#0078ff", self.hex_edit)

    def pick_color(self, title: str, initial: str, field: QLineEdit) -> None:
        """Run the color chooser. The window and the selected key follow it live;
        OK keeps the color, Cancel puts the old one back."""
        key, before = self.selected, field.text()

        def follow(value: str) -> None:
            field.setText(value)
            self.show_live(key, gm.parse_color(value))

        self.picking = True  # nothing is saved until the chooser closes
        self.save_timer.stop()
        try:
            value = self.dlg.askcolor(initial, title, follow)
        finally:
            self.picking = False
        field.setText(value or before)

        def end(_reply=None) -> None:
            self.show_live(key, None)

        # keep showing the color until the daemon has it, so the key doesn't flicker
        if not self.save(then=end):
            end()

    def show_live(self, key: str, color) -> None:
        """Show a color on the keyboard without saving it (None ends that). Only one
        request is under way at a time; the newest color wins."""
        self.live = (key, color) if color else None
        self.live_next = (key, color)
        self._send_live()

    def _send_live(self) -> None:
        if self.live_busy or self.live_next is None:
            return
        key, color = self.live_next
        self.live_next = None
        self.live_busy = True

        def sent(r: gm.Reply) -> None:
            self.live_busy = False
            if r.status == 400:
                self.set_message("Restart the daemon to see colors on the keyboard while "
                                 "choosing them.", "warn")
            self._send_live()

        self.bg(lambda: self.client.preview(key, color), sent)

    def on_trigger(self) -> None:
        self.edit(trigger=self.trigger_edit.text())

    def normalize_combo_field(self, field: QLineEdit) -> None:
        """Tidy up a typed combo when the field is left; untouched ones stay as they are."""
        if self.loading or not field.isModified():
            return
        try:
            text = gm.normalize_combo(field.text())
        except ValueError:
            return
        if text != field.text():
            field.setText(text)

    def on_type_selected(self) -> None:
        if self.loading:
            return
        self.show_action_page(self.type_box.currentData())
        self.on_action()

    def on_action(self) -> None:
        if self.loading or not self.doc:
            return
        t = self.type_box.currentData()
        a: dict = {"type": t}
        if t == "arrange":
            preset = self.arrange_preset_box.currentData()
            if preset:
                a["preset"] = preset
        elif t == "snap":
            a["direction"] = self.snap_box.currentData()
        elif t == "keys":
            a["keys"] = self.keys_edit.text().strip()
        elif t == "powertoys":
            a["tool"] = self.pt_box.currentData()
        elif t == "open":
            a["target"] = self.target_edit.text().strip()
        elif t == "run":
            a["command"] = [ln for ln in self.cmd_edit.toPlainText().split("\n") if ln.strip()]
            a["cwd"] = self.cwd_edit.text().strip()
        try:
            self.doc.set_action(self.selected, self.sel_app, a)
        except (gm.ConfigError, KeyError) as e:
            self.dlg.error("Can't edit", str(e))
            return
        self.after_edit()

    # recording
    def record_trigger(self) -> None:
        combo = self.dlg.record("Record trigger")
        if combo:
            self.trigger_edit.setText(combo)

    def record_keys(self) -> None:
        combo = self.dlg.record("Record keys to send")
        if combo:
            self.keys_edit.setText(combo)

    # browsing
    @staticmethod
    def _norm(p: str) -> str:
        return os.path.normpath(p) if p else p

    def browse_target_file(self) -> None:
        p = self.dlg.openfile("File or app to open")
        if p:
            self.target_edit.setText(self._norm(p))

    def browse_target_dir(self) -> None:
        p = self.dlg.opendir("Folder to open")
        if p:
            self.target_edit.setText(self._norm(p))

    def browse_program(self) -> None:
        p = self.dlg.openfile("Program to run", [
            ("Programs", "*.exe *.bat *.cmd *.com *.ps1"), ("All files", "*.*")])
        if not p:
            return
        lines = self.cmd_edit.toPlainText().split("\n")
        lines[0] = self._norm(p)
        self.cmd_edit.setPlainText("\n".join(lines))

    def browse_cwd(self) -> None:
        p = self.dlg.opendir("Start in folder")
        if p:
            self.cwd_edit.setText(self._norm(p))

    # drag and drop
    def swap_keys(self, source: str, target: str) -> None:
        if not self.doc:
            return
        try:
            changed = self.doc.swap_keys(source, target)
        except (gm.ConfigError, KeyError) as e:
            self.dlg.error("Can't move the key", str(e))
            return
        if not changed:
            return
        self.selected, self.sel_app = target, None
        self.invalid = {k: v for k, v in self.invalid.items() if not k.startswith("key.")}
        self.refresh_cells()
        self.load_key()
        self.after_edit()
        self.set_message(f"Swapped {source} and {target}. Ctrl+Z takes it back.")

    # row, test, preview
    def apply_row(self) -> None:
        if not self.doc:
            return
        try:
            changed = self.doc.apply_color_to_row(self.selected)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        color = self.doc.key_color(self.selected)
        what = gm.color_hex(color) if color else "iCUE color"
        self.set_message(f"Row color ({what}) applied to {', '.join(changed)}."
                         if changed else "The whole row already has that color.")
        self.after_edit()

    def _on_delete_shortcut(self) -> None:
        w = self.focusWidget()
        if isinstance(w, (QLineEdit, QPlainTextEdit, SettingSpinBox)):
            return
        if isinstance(w, KeyTile) or self.tabs.currentWidget() is self.tab_key:
            self.remove_macro()

    def remove_macro(self) -> None:
        """Clear the selected key's macro, label, trigger and apps, and set its RGB off."""
        if not self.doc:
            return
        name = self.selected
        had_invalid = any(k.startswith("key.") for k in self.invalid)
        if self.doc.is_key_clear(name) and not had_invalid:
            return
        try:
            changed = self.doc.clear_key(name)
        except (gm.ConfigError, KeyError) as e:
            self.dlg.error("Can't edit", str(e))
            return
        if not changed and not had_invalid:
            return
        self.sel_app = None
        self.invalid = {k: v for k, v in self.invalid.items() if not k.startswith("key.")}
        if self.preview_key == name:
            self.preview_timer.stop()
            self.preview_key = None
        self.save_problem = ""
        self.load_key()
        self.after_edit()
        self.set_message(f"Removed {name} (RGB off). Ctrl+Z takes it back.")
        then = (lambda _r=None: self.bg(lambda: self.client.led(name, "idle"))) \
            if self.daemon_level != "down" else None
        self.save(then=then)

    def test_macro(self) -> None:
        if not self.doc:
            return
        name, app = self.selected, self.sel_app
        a = self.doc.get_action(name, app)
        where = f"{name} in {app}" if app else name
        self.test_msg_is_result = True
        set_text(self.test_msg, f"Running {where}...", "muted")

        def done(r: gm.Reply):
            if r.ok:
                extra = (" It acts on whichever window has focus."
                         if a.get("type") in ("keys", "snap") else "")
                set_text(self.test_msg, f"{where}: action started.{extra}", "ok")
            else:
                set_text(self.test_msg, f"{name}: {r.error}", "err")

        def run(reload: gm.Reply | None) -> None:
            if reload is not None and not reload.ok:
                done(reload)
            else:
                self.bg(lambda: self.client.macro(name, app), done)

        if not self.save(then=run):
            set_text(self.test_msg, f"Not run, the change isn't saved: {self.save_problem}",
                     "err")

    def end_preview(self) -> None:
        self.preview_timer.stop()
        key, self.preview_key = self.preview_key, None
        if key:
            self.bg(lambda: self.client.led(key, "idle"))

    def start_preview(self, state: str, color) -> None:
        name = self.selected
        if self.preview_key and self.preview_key != name:
            self.end_preview()
        self.preview_key = name

        def done(r: gm.Reply):
            if not r.ok:
                self.set_message(f"Preview failed: {r.error}", "err")
                self.preview_key = None

        self.bg(lambda: self.client.led(name, state, color), done)
        self.preview_timer.start()
        self.set_message(f"Previewing {state} on {name}...")

    def preview_state(self, state: str) -> None:
        if self.daemon_level == "down":
            self.set_message("Preview needs the daemon to be running.", "warn")
            return
        self.start_preview(state, self.doc.get_state_color(state) if self.doc else None)

    # ---- window layout --------------------------------------------------------

    def fill_presets(self) -> None:
        default_name = self.doc.default_preset_name() if self.doc else gm.DEFAULT_PRESET
        presets = self.doc.list_presets() if self.doc else [default_name]
        if self.sel_preset not in presets:
            self.sel_preset = default_name
        was = self.loading
        self.loading = True
        try:
            self.preset_box.clear()
            for name in presets:
                self.preset_box.addItem(name, name)
            self.preset_box.setCurrentIndex(max(0, self.preset_box.findData(self.sel_preset)))
        finally:
            self.loading = was

    def on_preset_selected(self) -> None:
        if self.loading or not self.doc:
            return
        self.apply_program()
        name = self.preset_box.currentData()
        if not name or name == self.sel_preset:
            return
        self.sel_preset = name
        if self.sel_tile is not None and self.sel_tile not in self.zone_monitors():
            self.sel_tile = next(iter(self.editable_keys()), None)
        self.draw_layout()
        self.load_tile_editor()
        self.update_state()

    def _ask_preset_name(self, title: str, prompt: str, initial: str = "",
                         copy_from: str | None = None, rename_from: str | None = None) -> str | None:
        text = initial
        while True:
            text = self.dlg.text(title, prompt, text)
            if text is None:
                return None
            try:
                if rename_from is not None:
                    return self.doc.rename_preset(rename_from, text)
                return self.doc.create_preset(text, copy_from=copy_from)
            except (ValueError, KeyError, gm.ConfigError) as e:
                self.dlg.error(title, str(e))

    def _after_preset_change(self, msg: str) -> None:
        self.fill_presets()
        self.loading = True
        try:
            self.fill_action()
        finally:
            self.loading = False
        if self.sel_tile is not None and self.sel_tile not in self.zone_monitors():
            self.sel_tile = next(iter(self.editable_keys()), None)
        self.after_edit()
        self.load_tile_editor()
        self.set_message(msg)

    def new_preset(self) -> None:
        if not self.doc:
            return
        self.apply_program()
        name = self._ask_preset_name("New preset", "Name for the new layout preset:",
                                     f"Layout {len(self.doc.list_presets()) + 1}")
        if name:
            self.sel_preset = name
            self._after_preset_change(f"Created preset '{name}'.")

    def duplicate_preset(self) -> None:
        if not self.doc:
            return
        self.apply_program()
        src = self.sel_preset
        name = self._ask_preset_name(
            "Duplicate preset",
            f"Name for the copy of '{src}':",
            f"Layout {len(self.doc.list_presets()) + 1}" if self.doc.is_default_preset(src)
            else f"{src} copy",
            copy_from=src)
        if name:
            self.sel_preset = name
            self._after_preset_change(f"Duplicated '{src}' as '{name}'.")

    def rename_preset(self) -> None:
        if not self.doc:
            return
        self.apply_program()
        old = self.sel_preset
        name = self._ask_preset_name("Rename preset", f"New name for '{old}':",
                                     old, rename_from=old)
        if name and name != old:
            self.sel_preset = name
            self._after_preset_change(f"Renamed preset '{old}' to '{name}'.")

    def delete_preset(self) -> None:
        if not self.doc or len(self.doc.list_presets()) <= 1:
            return
        self.apply_program()
        name = self.sel_preset
        users = self.doc.preset_users(name)
        if self.doc.is_default_preset(name):
            next_name = self.doc.list_presets()[1]
            msg = f"Delete layout preset '{name}'? '{next_name}' will become the main layout."
            if users:
                msg += f"\n\nKeys using '{name}' ({', '.join(users)}) will use '{next_name}'."
        else:
            msg = f"Delete layout preset '{name}'?"
            if users:
                msg += f"\n\nKeys using it ({', '.join(users)}) will be reset to {self.doc.default_preset_name()}."
        if not self.dlg.yesno("Delete preset", msg):
            return
        self.doc.delete_preset(name, reset_keys=True)
        self.sel_preset = self.doc.default_preset_name()
        self._after_preset_change(f"Deleted preset '{name}'. Ctrl+Z takes it back.")

    def effective_monitors(self) -> list[dict]:
        """Snapshot monitors with any FancyZones layout override from the active preset applied."""
        if not self.snapshot:
            return []
        out = []
        for m in self.snapshot.monitors:
            ov = self.doc.get_preset_layout(m["name"], self.sel_preset) if self.doc else None
            name, lid, zones = gm.resolve_monitor_layout(m, ov)
            if (name, lid, zones) == (m["layout"], m["layout_id"], m["zones"]):
                out.append(m)
            else:
                out.append({**m, "layout": name, "layout_id": lid, "zones": zones})
        return out

    # snapshot (FancyZones layouts + running programs), read off the window's thread
    def refresh_snapshot(self) -> None:
        if self.snap_loading or self.closing:
            return
        self.snap_loading = True
        set_text(self.layout_msg, "Reading FancyZones layouts and running programs...", "muted")
        self.update_layout_controls()
        arrange = self.doc.data.get("arrange") if self.doc else None
        cfg = copy.deepcopy(arrange) if isinstance(arrange, dict) else {}
        provider = self.snapshot_provider
        self.bg(lambda: gm.fetch_snapshot(provider, cfg), self.on_snapshot)

    def on_snapshot(self, r: gm.Reply) -> None:
        self.snap_loading = False
        self.apply_program()
        if r.ok:
            self.snapshot, self.snap_error = r.data, ""
            set_text(self.layout_msg, "")
        else:
            self.snap_error = r.error
            set_text(self.layout_msg,
                     "Can't read the FancyZones layouts: " + r.error
                     + ("" if not self.snapshot else " (showing the previous reading)"), "err")
        editable = self.editable_keys()
        if self.sel_tile is None or self.sel_tile not in self.zone_monitors():
            self.sel_tile = next(iter(editable), None)
        self.draw_layout()
        self.load_tile_editor()
        self.update_state()

    def zone_monitors(self) -> dict:
        """(monitor, zone) -> monitor, for every tile of the current reading."""
        return {(m["name"], i): m for m in self.effective_monitors()
                for i in range(len(m["zones"]))}

    def editable_keys(self) -> list:
        return [k for k, m in self.zone_monitors().items() if gm.monitor_editable(m)]

    def draw_layout(self) -> None:
        monitors = self.effective_monitors()
        assignments = {m["name"]: self.doc.get_slots(m["name"], m["layout_id"], self.sel_preset)
                       for m in monitors if self.doc and m["layout_id"]}
        low = {m["name"]: self.doc.get_low_slots(m["name"], m["layout_id"], self.sel_preset)
               for m in monitors if self.doc and m["layout_id"]}
        message = ("Can't read the layouts." if self.snap_error else
                   "Reading layouts..." if self.snap_loading else "No monitors found.")
        self.view.set_content(monitors, assignments, self.sel_tile, message, low)

    # selection
    def select_tile(self, key) -> None:
        self.apply_program()  # a typed name belongs to the tile it was typed for
        if key is None or key == self.sel_tile:
            return
        self.sel_tile = key
        self.draw_layout()
        self.load_tile_editor()

    def on_view_focus(self) -> None:
        if self.sel_tile is None and self.view.tiles:
            self.sel_tile = self.view.tiles[0][0]
            self.draw_layout()
            self.load_tile_editor()

    def move_tile(self, direction: str) -> None:
        key = gm.neighbor_tile(self.view.tiles, self.sel_tile, direction)
        if key is not None:
            self.select_tile(key)

    def step_tile(self, step: int) -> bool:
        """False past either end, so Tab moves on to the next control."""
        order = [k for k, _ in self.view.tiles]
        if self.sel_tile not in order:
            return False
        i = order.index(self.sel_tile) + step
        if not 0 <= i < len(order):
            return False
        self.select_tile(order[i])
        return True

    def sel_meta(self):
        return self.view.meta.get(self.sel_tile) if self.sel_tile else None

    def program_choices(self, current=None) -> list[str]:
        programs = gm.merge_programs(self.snapshot.programs if self.snapshot else [],
                                     self.doc.configured_programs() if self.doc else [], current)
        return [gm.ANY_PROGRAM] + programs

    def _raw_monitor(self, name: str) -> dict | None:
        for m in (self.snapshot.monitors if self.snapshot else ()):
            if m["name"] == name:
                return m
        return None

    def load_tile_editor(self) -> None:
        meta = self.sel_meta()
        program = meta["program"] if meta else None
        self.loading = True
        try:
            self.prog_box.clear()
            self.prog_box.addItems(self.program_choices(program))
            self.prog_box.setCurrentText(program or gm.ANY_PROGRAM)
            self.slot_prio_box.setCurrentIndex(max(0, self.slot_prio_box.findData(
                meta["priority"] if meta else "normal")))
            self.mon_layout_box.clear()
            if not meta:
                self.tile_info.setText("No tile selected.")
                set_text(self.tile_usage, "")
            else:
                mon = meta["mon"]
                raw_mon = self._raw_monitor(mon["name"]) or mon
                fz_label = f"Active in FancyZones ({raw_mon['layout']})" if raw_mon["layout"] else "Active in FancyZones"
                self.mon_layout_box.addItem(fz_label, None)
                for opt in raw_mon.get("layout_options") or ():
                    self.mon_layout_box.addItem(f"{opt['name']} ({len(opt['zones'])} tiles)", opt["id"])
                ov = self.doc.get_preset_layout(mon["name"], self.sel_preset) if self.doc else None
                if ov and self.mon_layout_box.findData(ov) < 0:
                    self.mon_layout_box.addItem(f"{ov} (unavailable)", ov)
                self.mon_layout_box.setCurrentIndex(max(0, self.mon_layout_box.findData(ov)))

                z = meta["zone"]
                self.tile_info.setText(
                    f"{mon['name']} ({mon['title']}), tile {meta['idx'] + 1} of "
                    f"{len(mon['zones'])}, layout '{mon['layout']}', "
                    f"{int(z[2] - z[0])} x {int(z[3] - z[1])} px"
                    + ("" if meta["editable"] else
                       ". This monitor is ignored or not managed by FancyZones, so its tiles "
                       "can't be edited."))
                assign = self.doc.get_slots(mon["name"], mon["layout_id"], self.sel_preset) if self.doc else {}
                lines = [f"{p} has {len(t)} tiles ({', '.join(map(str, t))}): its first window "
                         f"goes to tile {t[0]}, the next to tile {t[1]}"
                         + (", and so on." if len(t) > 2 else ".")
                         for p, t in gm.program_usage(assign).items()]
                lines.append("With several tiles for one program, its Nth window goes to its "
                             "Nth tile (in tile-number order).")
                set_text(self.tile_usage, "\n".join(lines))
        finally:
            self.loading = False
        self.update_layout_controls()

    def update_layout_controls(self) -> None:
        meta = self.sel_meta()
        ok = bool(self.doc) and bool(meta) and meta["editable"]
        has_opts = bool(meta and (self._raw_monitor(meta["mon"]["name"]) or {}).get("layout_options"))
        for w in (self.mon_layout_lbl, self.mon_layout_box):
            w.setVisible(has_opts or bool(self.doc and meta and self.doc.get_preset_layout(meta["mon"]["name"], self.sel_preset)))
        self.mon_layout_box.setEnabled(ok)
        for w in (self.prog_box, self.prog_browse):
            w.setEnabled(ok)
        self.tile_clear_btn.setEnabled(ok and bool(meta["program"]))
        self.slot_prio_box.setEnabled(ok and bool(meta["program"]))
        self.mon_clear_btn.setEnabled(
            ok and bool(self.doc.get_slots(meta["mon"]["name"], meta["mon"]["layout_id"], self.sel_preset)))
        self.refresh_btn.setEnabled(not self.snap_loading)
        has_doc = bool(self.doc)
        self.preset_ren_btn.setEnabled(has_doc)
        self.preset_del_btn.setEnabled(has_doc and len(self.doc.list_presets()) > 1)

    # editing
    def apply_monitor_layout(self) -> None:
        meta = self.sel_meta()
        if self.loading or not self.doc or not meta or not meta["editable"]:
            return
        mon = meta["mon"]
        lid = self.mon_layout_box.currentData()
        try:
            changed = self.doc.set_preset_layout(mon["name"], lid, self.sel_preset)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        if changed:
            if self.sel_tile not in self.zone_monitors():
                self.sel_tile = next((k for k in self.zone_monitors() if k[0] == mon["name"]),
                                     next(iter(self.editable_keys()), None))
            self.after_edit()
            self.load_tile_editor()

    def apply_program(self) -> None:
        meta = self.sel_meta()
        if self.loading or not self.doc or not meta or not meta["editable"]:
            return
        mon = meta["mon"]
        try:
            changed = self.doc.set_slot(mon["name"], mon["layout_id"], meta["idx"],
                                        self.prog_box.currentText(), self.sel_preset)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        if changed:
            self.after_edit()
            self.load_tile_editor()

    def apply_slot_priority(self) -> None:
        meta = self.sel_meta()
        if self.loading or not self.doc or not meta or not meta["editable"]:
            return
        priority = self.slot_prio_box.currentData()
        self.apply_program()  # a typed name first, so the priority lands on it
        mon = meta["mon"]
        try:
            changed = self.doc.set_slot_priority(mon["name"], mon["layout_id"], meta["idx"],
                                                 priority, self.sel_preset)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        if changed:
            self.after_edit()
            self.load_tile_editor()

    def drop_tile(self, src, dst, copy: bool = False) -> None:
        """A tile dragged onto another: swap their programs, or copy with Ctrl."""
        self.apply_program()  # a typed name first, so it is what gets dragged
        a, b = self.view.meta.get(src), self.view.meta.get(dst)
        if not self.doc or not a or not b or not (a["editable"] and b["editable"]):
            return
        try:
            changed = self.doc.move_slot((a["mon"]["name"], a["mon"]["layout_id"], a["idx"]),
                                         (b["mon"]["name"], b["mon"]["layout_id"], b["idx"]),
                                         self.sel_preset, copy)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        self.sel_tile = dst
        if changed:
            self.after_edit()
        else:
            self.draw_layout()
        self.load_tile_editor()

    def browse_slot_program(self) -> None:
        p = self.dlg.openfile("Choose a program", [("Programs", "*.exe"), ("All files", "*.*")])
        name = gm.normalize_program(p)
        if name:
            self.prog_box.setCurrentText(name)
            self.apply_program()

    def clear_tile(self) -> None:
        self.prog_box.setCurrentText(gm.ANY_PROGRAM)
        self.apply_program()

    def clear_monitor(self) -> None:
        meta = self.sel_meta()
        if not self.doc or not meta or not meta["editable"]:
            return
        mon = meta["mon"]
        n = len(self.doc.get_slots(mon["name"], mon["layout_id"], self.sel_preset))
        if n and not self.dlg.yesno("Clear monitor", f"Clear all {n} tile assignment(s) of "
                                    f"{mon['name']} for layout '{mon['layout']}'? Other layouts "
                                    "keep theirs."):
            return
        self.doc.clear_layout_slots(mon["name"], mon["layout_id"], self.sel_preset)
        self.after_edit()
        self.load_tile_editor()

    # tidy via the daemon
    def tidy(self, dry_run: bool) -> None:
        self.apply_program()
        if not self.doc or self.daemon_level == "down":
            return
        default_name = self.doc.default_preset_name()
        preset = None if self.doc.is_default_preset(self.sel_preset) else self.sel_preset
        if not dry_run:
            what = f"using preset '{preset}' " if preset else ""
            if not self.dlg.yesno(
                    "Tidy now", f"This moves windows on your desktop {what}right now. Continue?"):
                return
        self.result.setPlainText("Working...")

        def run(reload: gm.Reply | None) -> None:
            if reload is not None and not reload.ok:
                self.on_tidy(reload, dry_run)
            else:
                self.bg(lambda: self.client.arrange(dry_run, preset=preset,
                                                    default_preset=default_name),
                        lambda r: self.on_tidy(r, dry_run))

        if not self.save(then=run):
            self.result.setPlainText(f"Not run, the change isn't saved: {self.save_problem}")

    def on_tidy(self, r: gm.Reply, dry_run: bool) -> None:
        if not r.ok:
            self.result.setPlainText(f"Failed: {r.error}")
            return
        d = r.data if isinstance(r.data, dict) else {}
        acts = [str(a) for a in d.get("actions") or []]
        head = (f"{'Would move' if dry_run else 'Moved'} {d.get('moves', len(acts))} of "
                f"{d.get('windows', '?')} windows ({d.get('overlapping', 0)} overlapping).")
        self.result.setPlainText(
            "\n".join([head] + (["  " + a for a in acts] if acts else ["Nothing to move."])))

    # ---- effects --------------------------------------------------------------

    def load_effects(self) -> None:
        if not self.doc:
            return
        self.loading = True
        try:
            self.invalid = {k: v for k, v in self.invalid.items() if not k.startswith("fx.")}
            for st in gm.COLOR_STATES:
                color = gm.color_hex(self.doc.get_state_color(st))
                self.state_edits[st].setText(color)
                self.state_swatches[st].show_color(color)
                set_text(self.state_msgs[st], "")
                set_flag(self.state_edits[st], "invalid", False)
            for s in gm.SETTINGS:
                value = self.doc.get_setting(s.name)
                try:  # the spin box clamps what it shows, so say when the file differs
                    gm.parse_number(str(value), s)
                    self.setting_spins[s.name].setValue(float(value))
                    set_text(self.setting_msgs[s.name], "")
                except ValueError as e:
                    set_text(self.setting_msgs[s.name], f"The file has {value!r}: {e}")
            self.admin_switch.setChecked(bool(self.doc.get_setting("run_as_admin")))
        finally:
            self.loading = False

    def on_run_as_admin(self, on: bool) -> None:
        if self.loading or not self.doc:
            return
        self.doc.set_setting("run_as_admin", bool(on))
        self.after_edit()

    def restart_daemon(self) -> None:
        """Save config, then (re)start the daemon with the configured elevation."""
        if self.smoke:
            return
        if self.doc and self.doc.dirty and not self.save():
            self.dlg.error("Can't restart daemon", f"Save failed:\n{self.save_problem}")
            return
        exe, args = app_paths.daemon_launch_parts()
        launch_args = [*args, "--config", self.config_path, "--replace"]
        want_admin = bool(self.doc and self.doc.get_setting("run_as_admin"))
        try:
            if want_admin:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", exe, subprocess.list2cmdline(launch_args), None, 0)
                if rc <= 32:
                    self.set_message("Daemon restart cancelled (UAC declined).", "warn")
                    return
            else:
                subprocess.Popen([exe, *launch_args, "--no-elevate"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except OSError as e:
            self.dlg.error("Restart daemon", f"Couldn't start the daemon.\n\n{e}")
            return
        self.set_message("Restarting daemon...", "muted")
        QTimer.singleShot(800, self.refresh_health)
        QTimer.singleShot(2000, self.refresh_health)

    def open_config_file(self) -> None:
        if not self.smoke:
            os.startfile(self.config_path)

    def open_config_folder(self) -> None:
        if not self.smoke:
            os.startfile(os.path.dirname(self.config_path))

    def on_state_color(self, st: str) -> None:
        if self.loading or not self.doc:
            return
        key = f"fx.color.{st}"
        try:
            color = gm.parse_color(self.state_edits[st].text())
            if color is None:
                raise ValueError("a color is required here")
        except ValueError as e:
            self.invalid[key] = f"{STATE_TEXT[st][0]} color: {e}"
            set_text(self.state_msgs[st], str(e))
            set_flag(self.state_edits[st], "invalid", True)
            self.after_edit()
            return
        self.invalid.pop(key, None)
        set_flag(self.state_edits[st], "invalid", False)
        set_text(self.state_msgs[st], "")
        self.state_swatches[st].show_color(gm.color_hex(color))
        try:
            self.doc.set_state_color(st, color)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
        self.after_edit()

    def choose_state_color(self, st: str) -> None:
        if self.doc:
            self.pick_color(f"{STATE_TEXT[st][0]} color",
                            gm.color_hex(self.doc.get_state_color(st)), self.state_edits[st])

    def on_setting(self, name: str) -> None:
        if self.loading or not self.doc:
            return
        s = gm.SETTINGS_BY_NAME[name]
        spin = self.setting_spins[name]
        self.doc.set_setting(name, gm.parse_number(spin.textFromValue(spin.value()), s))
        set_text(self.setting_msgs[name], "")
        self.after_edit()

    # ---- saving, undo, closing ------------------------------------------------

    def autosave(self) -> None:
        if not self.picking:
            self.save()

    def save_now(self) -> None:
        """Ctrl+S: don't wait for the pause."""
        self.apply_program()  # Ctrl+S doesn't move focus out of the program box
        self.save()

    def save(self, then=None, record: bool = True) -> bool:
        """Write pending edits and tell the daemon. False if they can't be saved (yet).

        `then(reply)` runs once the daemon has answered: the reply to the reload, or
        None if there was nothing to tell it.
        """
        self.save_timer.stop()
        doc = self.doc
        if doc is None or self.asking:
            return False
        if not doc.dirty:
            self.save_problem = ""
            if then:
                if self.reloads:
                    self.after_reload.append(then)
                else:
                    then(None)
            return True
        try:
            try:
                doc.save(record=record)
            except gm.ConflictError:
                self.asking = True
                try:
                    choice = self.dlg.choice(
                        "Config changed on disk",
                        "config.json was changed by something else.\n\n"
                        "Overwrite replaces it with your version (the other version is kept "
                        "as config.json.bak). Reload drops your latest change and loads the "
                        "file as it is now.",
                        [("Overwrite", "overwrite"), ("Reload", "reload"), ("Cancel", "cancel")],
                        "cancel")
                finally:
                    self.asking = False
                if choice == "reload":
                    self.reload_from_disk()
                    return False
                if choice != "overwrite":
                    return self._not_saved("config.json was changed by something else")
                doc.save(overwrite=True, record=record)
        except gm.ValidationFailed as e:
            return self._not_saved(e.problems[0])
        except (OSError, gm.ConfigError) as e:
            return self._not_saved(str(e))
        self.save_problem = ""
        if self.msg_lbl.property("role") == "warn":
            self.set_message("")  # an earlier problem that no longer applies
        self.reloads += 1
        if then:
            self.after_reload.append(then)
        self.update_state()
        self.bg(self.client.reload, self._reloaded)
        return True

    def _not_saved(self, why: str) -> bool:
        self.save_problem = why
        self.set_message(f"Not saved yet: {why}", "warn")
        self.update_state()
        return False

    def _reloaded(self, r: gm.Reply) -> None:
        self.reloads -= 1
        clean, text = gm.describe_reload(r)
        # Only problems are reported, and without popups: this follows every edit.
        if not clean:
            self.set_message(" ".join(text.split()), "warn")
        self.msg_lbl.setToolTip("" if clean else text)
        self.update_state()
        if not self.reloads:
            waiting, self.after_reload = self.after_reload, []
            for then in waiting:
                then(r)

    def undo(self) -> None:
        if self.doc is None:
            self.reload_from_disk("Loaded from disk.")  # the "Retry loading" button
            return
        self.save_timer.stop()
        if not self.doc.undo():
            self.set_message("Nothing to undo.")
            return
        self.save_problem = ""
        self.invalid.clear()
        self.test_msg_is_result = False
        self.refresh_all()
        self.save(then=lambda _r: self.set_message("Undone.", "ok"), record=False)

    def reload_from_disk(self, message: str = "Loaded from disk.", quiet: bool = False) -> None:
        """Replace what is shown with the file. `quiet` reports failure in the status
        bar only (the file may be half-written)."""
        self.save_timer.stop()
        try:
            if self.doc:
                self.doc.revert()
            else:
                self.try_load()
                if self.doc is None:
                    raise gm.ConfigError(self.load_error)
        except gm.ConfigError as e:
            if quiet:
                self.set_message(str(e).replace("\n", " "), "warn")
            else:
                self.load_error = str(e)
                self.dlg.error("Can't reload the config", str(e))
                self.update_state()
            return
        self.load_error = ""
        self.save_problem = ""
        self.invalid.clear()
        self.client = self.fixed_client or self.doc.client()
        self.test_msg_is_result = False
        self.refresh_all()
        self.set_message(message)

    def closeEvent(self, event) -> None:
        if not self.closing:
            self.apply_program()
            if self.doc and self.doc.dirty and not self.save():
                if not self.dlg.yesno(
                        "Not saved", f"The latest change can't be saved:\n{self.save_problem}"
                        "\n\nClose anyway and lose it?"):
                    event.ignore()
                    return
            self.shut_down()
        event.accept()

    def shut_down(self) -> None:
        self.closing = True
        for timer in (self.health_timer, self.preview_timer, self.save_timer):
            timer.stop()
        key, self.preview_key = self.preview_key, None
        if self.daemon_level == "down" and self.health_seen:
            return
        try:  # short timeouts; the process may be gone before a background call is
            if self.reloads:
                self.client.reload()
            if key:
                self.client.led(key, "idle")  # leave nothing glowing
        except Exception:  # noqa: BLE001
            pass


def dispose(editor: Editor) -> None:
    """Destroy the window while Qt is still running. Left to the interpreter's exit, the
    widgets can be freed after the application object, which crashes."""
    delete(editor)


def _show_errors() -> None:
    """pythonw and the exe have no console: show unexpected errors instead of hiding them."""
    def report(kind, value, trace):
        import traceback
        text = "".join(traceback.format_exception(kind, value, trace))
        sys.__excepthook__(kind, value, trace)
        QMessageBox.critical(None, "Unexpected error", text[-1500:])
    sys.excepthook = report


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetPropW.restype = wt.HANDLE
_user32.GetPropW.argtypes = [wt.HWND, wt.LPCWSTR]
_user32.SetPropW.restype = wt.BOOL
_user32.SetPropW.argtypes = [wt.HWND, wt.LPCWSTR, wt.HANDLE]
_user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.IsWindow.argtypes = [wt.HWND]
_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
WM_CLOSE = 0x0010


def instance_mark(config: str) -> str:
    """Window property that marks an editor of this config file (see --replace)."""
    key = os.path.normcase(os.path.abspath(config)).encode("utf-8")
    return "GKeyLightsEditor:" + hashlib.sha1(key).hexdigest()[:16]


def editor_windows(config: str) -> list[int]:
    mark, found = instance_mark(config), []

    def check(hwnd, _lparam):
        if _user32.GetPropW(hwnd, mark):
            found.append(hwnd)
        return True

    _user32.EnumWindows(_WNDENUMPROC(check), 0)
    return found


def close_editors(config: str, timeout: float = 15.0) -> bool:
    """Ask every open editor of this config to close, as if its close button was clicked
    (it saves a pending edit first). True once they are gone; False if one is still open,
    e.g. because it asks whether to drop a change it can't save."""
    windows = editor_windows(config)
    for hwnd in windows:
        _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    end = time.monotonic() + timeout
    while any(_user32.IsWindow(h) for h in windows):
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G-key macro and lighting editor")
    ap.add_argument("--config", help="default: config.json next to this file; "
                                     "installed: in %%APPDATA%%\\G-Key Lights")
    ap.add_argument("--smoke", action="store_true",
                    help="build the window off screen, exercise it, exit 0 (no config writes)")
    ap.add_argument("--smoke-log", help="with --smoke: write the output to this file "
                                        "(the installed exe has no console)")
    ap.add_argument("--settings", help="GUI settings file (default: %%LOCALAPPDATA%%\\gkeys-gui)")
    ap.add_argument("--replace", action="store_true",
                    help="close the editors of the same config first (they save), then open; "
                         "opens nothing if one stays open")
    args = ap.parse_args(argv)
    if args.smoke and (args.smoke_log or not sys.stderr):
        sys.stdout = sys.stderr = open(args.smoke_log or os.devnull, "w", encoding="utf-8")
    try:
        config = args.config or str(app_paths.config_path())
    except OSError as e:  # the window then says the config can't be opened
        config = os.path.join(HERE, "config.json")
        print(f"Can't create the config: {e}", file=sys.stderr)
    if args.replace and not args.smoke and not close_editors(config):
        return 1  # the old editor is still open, and says why
    if not args.smoke:  # held until exit, so the installer can tell the editor is open
        ctypes.windll.kernel32.CreateMutexW(None, False, EDITOR_MUTEX)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    if args.smoke:
        import gui_smoke
        return gui_smoke.run(Editor, config, args.settings, dispose)
    _show_errors()
    try:
        editor = Editor(config, settings_path=args.settings or gm.default_settings_path())
    except Exception:  # noqa: BLE001
        import traceback
        QMessageBox.critical(None, "G-key editor failed to start",
                             traceback.format_exc()[-1500:])
        return 1
    editor.show()
    _user32.SetPropW(int(editor.winId()), instance_mark(config), 1)
    code = app.exec()
    dispose(editor)
    return code


if __name__ == "__main__":
    sys.exit(main())
