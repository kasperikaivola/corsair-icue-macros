"""The editor's dialogs, plus the stand-ins headless runs use instead of the real thing."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

import gui_model as gm
from gui_widgets import set_flag, set_titlebar_dark


class RecordDialog(QDialog):
    """Waits for a key combination. `result_combo` is set when one was pressed."""

    def __init__(self, parent, title: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.recorder = gm.ComboRecorder()
        self.result_combo: str | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        heading = QLabel("Press the key combination now")
        set_flag(heading, "role", "heading")
        self.shown = QLabel(self.recorder.message)
        set_flag(self.shown, "role", "title")
        self.shown.setMinimumWidth(420)
        note = QLabel("Esc on its own cancels. Some combos (Win+L, Ctrl+Alt+Del)\n"
                      "are taken by Windows: type those in instead.")
        set_flag(note, "role", "muted")
        for label in (heading, self.shown, note):
            label.setAlignment(Qt.AlignCenter)
            layout.addWidget(label)
        cancel = QPushButton("Cancel")
        cancel.setFocusPolicy(Qt.NoFocus)  # every key belongs to the recorder
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        layout.addWidget(cancel, 0, Qt.AlignCenter)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFocus()

    def event(self, event) -> bool:
        kind = event.type()
        if kind == QEvent.ShortcutOverride:
            event.accept()
            return True
        if kind == QEvent.KeyPress:
            self._press(event)
            return True
        if kind == QEvent.KeyRelease:
            self.recorder.release(event.nativeVirtualKey())
            self.shown.setText(self.recorder.message)
            return True
        return super().event(event)

    def _press(self, event) -> None:
        vk, held = event.nativeVirtualKey(), event.modifiers()
        # the modifier bits gm.ComboRecorder expects
        state = ((0x1 if held & Qt.ShiftModifier else 0)
                 | (0x4 if held & Qt.ControlModifier else 0)
                 | (0x20000 if held & Qt.AltModifier else 0))
        if vk == 27 and not self.recorder.held and not state:
            self.reject()
            return
        combo = self.recorder.press(vk, state)
        if combo:
            self.result_combo = combo
            self.accept()
        else:
            self.shown.setText(self.recorder.message)


class RealDialogs:
    """Modal dialogs. With `headless` (smoke test only) a dialog is never put on screen
    and `driver` is called once with it to answer."""

    def __init__(self, editor, headless: bool = False):
        self.editor, self.headless = editor, headless
        self.driver = None

    def _run(self, dialog: QDialog) -> int:
        set_titlebar_dark(dialog, self.editor.theme.dark)
        if self.headless:
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            QTimer.singleShot(20, lambda: self._drive(dialog))
        return dialog.exec()

    def _drive(self, dialog: QDialog) -> None:
        fn, self.driver = self.driver, None
        try:
            if fn:
                fn(dialog)
        finally:
            if dialog.isVisible():
                dialog.reject()

    def _box(self, icon, title: str, message: str, buttons, default):
        box = QMessageBox(icon, title, message, buttons, self.editor)
        box.setDefaultButton(default)
        return QMessageBox.StandardButton(self._run(box))

    def error(self, title, message):
        self._box(QMessageBox.Critical, title, message, QMessageBox.Ok, QMessageBox.Ok)

    def warning(self, title, message):
        self._box(QMessageBox.Warning, title, message, QMessageBox.Ok, QMessageBox.Ok)

    def yesno(self, title, message) -> bool:
        return self._box(QMessageBox.Question, title, message,
                         QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes

    def yesnocancel(self, title, message):
        """True, False, or None for cancel."""
        answer = self._box(QMessageBox.Question, title, message,
                           QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
        return {QMessageBox.Yes: True, QMessageBox.No: False}.get(answer)

    def askcolor(self, initial: str, title: str, on_change=None):
        """'#rrggbb', or None for cancel. `on_change('#rrggbb')` follows the selection
        while the chooser is open."""
        dialog = QColorDialog(QColor(initial), self.editor)
        dialog.setWindowTitle(title)
        dialog.setOption(QColorDialog.DontUseNativeDialog)  # follows the theme
        if on_change:
            dialog.currentColorChanged.connect(lambda color: on_change(color.name()))
        if not self.headless:  # beside the key grid, so the keys stay visible
            dialog.move(self.editor.tabs.mapToGlobal(QPoint(60, 40)))
        return dialog.selectedColor().name() if self._run(dialog) == QDialog.Accepted else None

    def openfile(self, title, filetypes=None) -> str:
        """filetypes: [(name, "*.a *.b"), ...]"""
        filters = ";;".join(f"{name} ({patterns})" for name, patterns in filetypes or [])
        return QFileDialog.getOpenFileName(self.editor, title, "", filters)[0]

    def opendir(self, title) -> str:
        return QFileDialog.getExistingDirectory(self.editor, title)

    def _form(self, title: str, message: str):
        dialog = QDialog(self.editor)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)
        label = QLabel(message)
        label.setWordWrap(True)
        label.setMinimumWidth(420)
        layout.addWidget(label)
        return dialog, layout

    def choice(self, title, message, buttons, default):
        """buttons: [(text, value)]. Closing the window gives `default`."""
        dialog, layout = self._form(title, message)
        result = [default]
        row = QHBoxLayout()
        row.addStretch()
        for text, value in buttons:
            button = QPushButton(text)

            def pick(_checked=False, v=value):
                result[0] = v
                dialog.accept()

            button.clicked.connect(pick)
            button.setDefault(value == default)
            row.addWidget(button)
        layout.addLayout(row)
        self._run(dialog)
        return result[0]

    def text(self, title, message, initial=""):
        dialog, layout = self._form(title, message)
        dialog.edit = QLineEdit(initial)
        dialog.edit.selectAll()
        layout.addWidget(dialog.edit)
        row = QHBoxLayout()
        row.addStretch()
        ok, cancel = QPushButton("OK"), QPushButton("Cancel")
        ok.setDefault(True)
        ok.clicked.connect(dialog.accept)
        cancel.clicked.connect(dialog.reject)
        row.addWidget(ok)
        row.addWidget(cancel)
        layout.addLayout(row)
        dialog.edit.setFocus()
        return dialog.edit.text() if self._run(dialog) == QDialog.Accepted else None

    def record(self, title: str):
        dialog = RecordDialog(self.editor, title)
        self._run(dialog)
        combo = dialog.result_combo
        if not combo:
            return None
        try:
            return gm.normalize_combo(combo)
        except ValueError:
            return combo


class StubDialogs:
    """Dialogs that show nothing: they record the call and return a canned answer."""

    def __init__(self, **answers):
        self.calls: list[tuple] = []
        self.answers = {"yesno": True, "yesnocancel": True, "choice": "cancel", **answers}

    def _rec(self, kind, *args):
        self.calls.append((kind, *args))
        v = self.answers.get(kind)
        return v(*args) if callable(v) else v

    def error(self, title, msg):
        self._rec("error", title, msg)

    def warning(self, title, msg):
        self._rec("warning", title, msg)

    def yesno(self, title, msg):
        return bool(self._rec("yesno", title, msg))

    def yesnocancel(self, title, msg):
        return self._rec("yesnocancel", title, msg)

    def askcolor(self, initial, title, on_change=None):
        return self._rec("askcolor", initial, title, on_change)

    def openfile(self, title, filetypes=None):
        return self._rec("openfile", title) or ""

    def opendir(self, title):
        return self._rec("opendir", title) or ""

    def choice(self, title, message, buttons, default):
        return self._rec("choice", title, message, buttons, default) or default

    def text(self, title, message, initial=""):
        return self._rec("text", title, message, initial)

    def record(self, title):
        return self._rec("record", title)


class StubAutostart:
    """Stands in for autostart.Autostart in headless runs: nothing touches the registry."""

    def __init__(self):
        self.on, self.error = False, ""

    def is_enabled(self) -> bool:
        return self.on

    def set(self, on: bool) -> None:
        if self.error:
            raise OSError(self.error)
        self.on = on
