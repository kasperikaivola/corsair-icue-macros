"""Qt building blocks for the G-key editor: the theme and the custom-painted widgets.

Colors come from gm.PALETTES, which the tests hold to contrast rules.
"""

from __future__ import annotations

import ctypes

from PySide6.QtCore import (
    QEvent,
    QLocale,
    QMimeData,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTemporaryDir,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QFont,
    QFontMetricsF,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDoubleSpinBox,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QWidget,
)

import gui_model as gm

KEY_MIME = "application/x-gkey"  # a G-key tile being dragged
KEYBOARD_FOCUS = (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason,
                  Qt.OtherFocusReason)


def set_flag(widget: QWidget, name: str, value) -> None:
    """Set a property the style sheet selects on, and restyle."""
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def set_text(label: QLabel, text: str, role: str | None = None) -> None:
    """Text and color role of a message label; an empty one takes no space."""
    if role is not None:
        set_flag(label, "role", role)
    label.setText(text)
    label.setVisible(bool(text))


def set_titlebar_dark(window: QWidget, dark: bool) -> bool:
    """Dark (or light) title bar via DWM. Attribute 20, or 19 on older Windows 10. Never raises."""
    try:
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
                                              ctypes.c_uint]
        hwnd = ctypes.c_void_p(int(window.winId()))
        value = ctypes.c_int(1 if dark else 0)
        done = any(dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), 4) == 0
                   for attr in (20, 19))
        if done and window.isVisible() and not window.testAttribute(Qt.WA_DontShowOnScreen):
            # Windows 10 repaints the title bar only when the window (de)activates
            user32 = ctypes.WinDLL("user32")
            user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                            ctypes.c_ssize_t]
            active = window.isActiveWindow()
            user32.SendMessageW(hwnd, 0x86, int(not active), 0)  # WM_NCACTIVATE
            user32.SendMessageW(hwnd, 0x86, int(active), 0)
        return done
    except Exception:  # noqa: BLE001
        return False


# ---- theme --------------------------------------------------------------------


class Theme:
    """Fusion style with our palettes and a style sheet on top."""

    def __init__(self, app: QApplication):
        self.app = app
        self.mode = "dark"
        self.p = gm.PALETTES["dark"]
        self._icons = QTemporaryDir()  # arrows for the style sheet, drawn per theme
        app.setStyle("Fusion")
        app.setFont(QFont("Segoe UI", 9))

    @property
    def dark(self) -> bool:
        return self.mode == "dark"

    def color(self, name: str) -> QColor:
        return QColor(self.p[name])

    def apply(self, mode: str) -> None:
        self.mode = mode if mode in gm.PALETTES else "dark"
        self.p = gm.PALETTES[self.mode]
        self.app.setPalette(self._palette())
        self.app.setStyleSheet(self._style_sheet())

    def _palette(self) -> QPalette:
        pal = QPalette()
        for role, name in (
                (QPalette.Window, "bg"), (QPalette.WindowText, "fg"), (QPalette.Base, "field"),
                (QPalette.AlternateBase, "button"), (QPalette.Text, "fg"),
                (QPalette.Button, "button"), (QPalette.ButtonText, "fg"),
                (QPalette.Highlight, "select_bg"), (QPalette.HighlightedText, "select_fg"),
                (QPalette.ToolTipBase, "tooltip_bg"), (QPalette.ToolTipText, "tooltip_fg"),
                (QPalette.PlaceholderText, "muted"), (QPalette.Link, "accent"),
                (QPalette.Light, "button_hover"), (QPalette.Midlight, "button_hover"),
                (QPalette.Mid, "thumb"), (QPalette.Dark, "trough")):
            pal.setColor(role, self.color(name))
        for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
            pal.setColor(QPalette.Disabled, role, self.color("disabled"))
        pal.setColor(QPalette.Disabled, QPalette.Base, self.color("field_disabled"))
        return pal

    def _arrow(self, direction: str, color: str) -> str:
        """A chevron image for the style sheet; returns its path."""
        path = f"{self._icons.path()}/{direction}-{color.lstrip('#')}.png"
        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(color), 3.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        y = (12, 21) if direction == "down" else (20, 11)
        painter.drawPolyline(QPolygonF([QPointF(7, y[0]), QPointF(16, y[1]), QPointF(25, y[0])]))
        painter.end()
        pixmap.save(path)
        return path

    def _style_sheet(self) -> str:
        p = self.p
        accent_hover = self.color("accent").lighter(112).name()
        down, up = self._arrow("down", p["fg"]), self._arrow("up", p["fg"])
        down_off, up_off = self._arrow("down", p["disabled"]), self._arrow("up", p["disabled"])
        line = p["button_hover"]  # quiet separators and card edges
        return f"""
QLabel[role="title"] {{ font-size: 15pt; font-weight: 600; }}
QLabel[role="heading"] {{ font-weight: 600; }}
QLabel[role="muted"] {{ color: {p['muted']}; }}
QLabel[role="small"] {{ color: {p['muted']}; font-size: 8pt; }}
QLabel[role="err"] {{ color: {p['err']}; }}
QLabel[role="warn"] {{ color: {p['warn']}; font-weight: 600; }}
QLabel[role="ok"] {{ color: {p['ok']}; }}
QFrame[role="line"] {{ background: {line}; border: none; max-height: 1px; min-height: 1px; }}

QGroupBox {{ border: 1px solid {line}; border-radius: 8px; margin-top: 9px; padding: 12px 8px 8px 8px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; color: {p['muted']}; }}

QPushButton {{ background: {p['button']}; color: {p['fg']}; border: 1px solid {line};
  border-radius: 6px; padding: 5px 12px; }}
QPushButton:hover {{ background: {p['button_hover']}; }}
QPushButton:pressed {{ background: {p['button_pressed']}; }}
QPushButton:focus {{ border-color: {p['accent']}; }}
QPushButton:disabled {{ background: {p['button_disabled']}; color: {p['disabled']}; }}
QPushButton[primary="true"] {{ background: {p['accent']}; color: {p['accent_fg']};
  border-color: {p['accent']}; font-weight: 600; padding: 6px 18px; }}
QPushButton[primary="true"]:hover {{ background: {accent_hover}; }}
QPushButton[primary="true"]:focus {{ border-color: {p['focus']}; }}
QPushButton[primary="true"]:disabled {{ background: {p['button_disabled']}; color: {p['disabled']};
  border-color: {line}; }}

QLineEdit, QPlainTextEdit, QComboBox, QAbstractSpinBox {{ background: {p['field']};
  color: {p['fg']}; border: 1px solid {p['thumb']}; border-radius: 6px; padding: 4px 8px;
  selection-background-color: {p['select_bg']}; selection-color: {p['select_fg']}; }}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {{
  border-color: {p['accent']}; }}
QLineEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {{
  background: {p['field_disabled']}; color: {p['disabled']}; border-color: {line}; }}
QLineEdit[invalid="true"] {{ background: {p['err_bg']}; border-color: {p['err']}; }}
QComboBox QLineEdit {{ background: transparent; border: none; padding: 0; }}

QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right;
  width: 22px; border: none; }}
QComboBox::down-arrow {{ image: url("{down}"); width: 11px; height: 11px; }}
QComboBox::down-arrow:disabled {{ image: url("{down_off}"); }}
QComboBox QAbstractItemView {{ background: {p['field']}; color: {p['fg']};
  border: 1px solid {p['thumb']}; padding: 3px; outline: 0;
  selection-background-color: {p['select_bg']}; selection-color: {p['select_fg']}; }}

QAbstractSpinBox {{ padding-right: 22px; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ subcontrol-origin: border;
  width: 20px; border: none; background: transparent; }}
QAbstractSpinBox::up-button {{ subcontrol-position: top right; }}
QAbstractSpinBox::down-button {{ subcontrol-position: bottom right; }}
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover {{
  background: {p['button_hover']}; }}
QAbstractSpinBox::up-arrow {{ image: url("{up}"); width: 9px; height: 9px; }}
QAbstractSpinBox::down-arrow {{ image: url("{down}"); width: 9px; height: 9px; }}
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off {{ image: url("{up_off}"); }}
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off {{ image: url("{down_off}"); }}

QTabWidget::pane {{ border: 1px solid {line}; border-radius: 8px; top: -1px; }}
QTabBar::tab {{ background: transparent; color: {p['tab_fg']}; border: none;
  border-bottom: 2px solid transparent; padding: 7px 16px; margin-right: 2px; }}
QTabBar::tab:hover {{ background: {p['tab_hover']}; border-top-left-radius: 6px;
  border-top-right-radius: 6px; }}
QTabBar::tab:selected {{ color: {p['tab_sel_fg']}; border-bottom-color: {p['accent']};
  font-weight: 600; }}

QToolTip {{ background: {p['tooltip_bg']}; color: {p['tooltip_fg']};
  border: 1px solid {p['thumb']}; padding: 4px 6px; }}

QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {p['thumb']}; border-radius: 3px; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {p['thumb_hover']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


# ---- small widgets ------------------------------------------------------------


class Swatch(QPushButton):
    """A color sample; clicking it opens the color chooser."""

    def __init__(self, theme: Theme):
        super().__init__()
        self.theme = theme
        self.value: str | None = None  # "#rrggbb", or None for "no color"
        self.setFixedSize(46, 28)
        self.setCursor(Qt.PointingHandCursor)

    def show_color(self, value: str | None, empty_text: str = "") -> None:
        self.value = value
        p = self.theme.p
        bg = value or p["unset_bg"]
        self.setText("" if value else empty_text)
        self.setStyleSheet(
            f"QPushButton {{ background: {bg}; color: {p['unset_fg']}; border: 1px solid "
            f"{p['thumb']}; border-radius: 6px; padding: 0; font-size: 8pt; }}"
            f"QPushButton:focus, QPushButton:hover {{ border: 2px solid {p['accent']}; }}")


class ToggleSwitch(QAbstractButton):
    """An on/off switch with its label."""

    def __init__(self, theme: Theme, text: str):
        super().__init__()
        self.theme = theme
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self._keyboard = False

    def sizeHint(self) -> QSize:
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 48, 26)

    minimumSizeHint = sizeHint

    def focusInEvent(self, event) -> None:
        self._keyboard = event.reason() in KEYBOARD_FOCUS
        super().focusInEvent(event)

    def paintEvent(self, _event) -> None:
        t = self.theme
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        on, enabled = self.isChecked(), self.isEnabled()
        track = QRectF(1, (self.height() - 18) / 2, 34, 18)
        painter.setPen(QPen(t.color("focus"), 1.5) if self.hasFocus() and self._keyboard
                       else Qt.NoPen)
        painter.setBrush(t.color("accent" if on and enabled else "thumb"))
        painter.drawRoundedRect(track, 9, 9)
        painter.setPen(Qt.NoPen)
        painter.setBrush(t.color("accent_fg" if on else "fg" if t.dark else "field"))
        painter.drawEllipse(QRectF(track.x() + (18 if on else 2), track.y() + 2, 14, 14))
        painter.setPen(t.color("fg" if enabled else "disabled"))
        painter.drawText(QRectF(42, 0, self.width() - 42, self.height()),
                         Qt.AlignVCenter | Qt.AlignLeft, self.text())


class FlowLayout(QLayout):
    """Wraps items onto new rows when horizontal space runs out, stretching expanding items."""

    def __init__(self, parent: QWidget | None = None, spacing: int = 6):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), dry=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, dry=False)

    def sizeHint(self) -> QSize:
        m = self.contentsMargins()
        visible = [i for i in self._items if not i.isEmpty()]
        w = sum(i.sizeHint().width() for i in visible) + max(0, len(visible) - 1) * self._spacing
        h = max((i.sizeHint().height() for i in visible), default=0)
        return QSize(w + m.left() + m.right(), h + m.top() + m.bottom())

    def minimumSize(self) -> QSize:
        m = self.contentsMargins()
        visible = [i for i in self._items if not i.isEmpty()]
        w = max((i.minimumSize().width() for i in visible), default=0)
        h = max((i.minimumSize().height() for i in visible), default=0)
        return QSize(w + m.left() + m.right(), h + m.top() + m.bottom())

    def _do_layout(self, rect: QRect, dry: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        rows: list[list[tuple[QLayoutItem, QSize]]] = []
        cur: list[tuple[QLayoutItem, QSize]] = []
        x = eff.x()
        for item in self._items:
            if item.isEmpty():
                continue
            sz = item.sizeHint()
            if cur and x + sz.width() > eff.right() + 1:
                rows.append(cur)
                cur = []
                x = eff.x()
            cur.append((item, sz))
            x += sz.width() + self._spacing
        if cur:
            rows.append(cur)

        y = eff.y()
        for row_items in rows:
            row_h = max(sz.height() for _, sz in row_items)
            if not dry:
                used = sum(sz.width() for _, sz in row_items) + max(0, len(row_items) - 1) * self._spacing
                extra = max(0, eff.width() - used)
                expanding = [idx for idx, (it, _) in enumerate(row_items)
                             if it.expandingDirections() & Qt.Horizontal]
                rx = eff.x()
                for idx, (item, sz) in enumerate(row_items):
                    w = min(eff.width(), sz.width()) if len(row_items) == 1 else sz.width()
                    if expanding and idx in expanding and extra > 0:
                        share = extra // len(expanding)
                        w += share + (1 if idx == expanding[0] else 0) * (extra % len(expanding))
                    iy = y + (row_h - sz.height()) // 2
                    item.setGeometry(QRect(QPoint(rx, iy), QSize(w, sz.height())))
                    rx += w + self._spacing
            y += row_h + self._spacing
        if rows:
            y -= self._spacing
        return y - rect.y() + m.bottom()


class SettingSpinBox(QDoubleSpinBox):
    """Numbers without trailing zeros that accept a decimal comma as well as a point."""

    def __init__(self, lo: float, hi: float, whole: bool):
        super().__init__()
        self.setLocale(QLocale.c())
        self.setDecimals(0 if whole else 3)
        self.setRange(lo, hi)
        self.setSingleStep(1 if whole or hi > 60 else 0.05 if hi <= 1 else 0.1)
        self.setFixedWidth(96)

    def textFromValue(self, value: float) -> str:
        text = f"{value:.{self.decimals()}f}"
        return text.rstrip("0").rstrip(".") if "." in text else text

    def validate(self, text: str, pos: int):
        return super().validate(text.replace(",", "."), pos)

    def valueFromText(self, text: str) -> float:
        return super().valueFromText(text.replace(",", "."))


# ---- the key grid -------------------------------------------------------------


class KeyTile(QAbstractButton):
    """One G-key in its resting color. Repaints only when what it shows changes.
    Drag one onto another to swap them."""

    step = Signal(int, int)  # arrow keys: rows, columns
    jump = Signal(int)  # Home / End: key number
    dropped = Signal(str)  # name of the key dragged onto this one
    remove_requested = Signal()  # Delete key pressed while tile has focus

    def __init__(self, theme: Theme, name: str):
        super().__init__()
        self.theme, self.name = theme, name
        self.title, self.tag, self.label, self.trigger, self.summary = name, "", "", "", ""
        self.fill: str | None = None  # None = the iCUE color
        self.text_color: str | None = None
        self.strong_tag = False
        self.selected = False
        self.drop_target = False
        self._keyboard = False
        self._pressed_at = None  # where a drag may start
        self.setAcceptDrops(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setAttribute(Qt.WA_Hover)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def sizeHint(self) -> QSize:
        return QSize(118, 78)

    def minimumSizeHint(self) -> QSize:
        return QSize(72, 38)  # room for the name and the label

    def show_data(self, **data) -> None:
        if any(getattr(self, k) != v for k, v in data.items()):
            for k, v in data.items():
                setattr(self, k, v)
            self.setFocusPolicy(Qt.StrongFocus if self.selected else Qt.ClickFocus)
            self.setAccessibleName(f"{self.name} {self.label}".strip())
            self.update()

    def focusInEvent(self, event) -> None:
        self._keyboard = event.reason() in KEYBOARD_FOCUS
        super().focusInEvent(event)

    # -- dragging

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._pressed_at = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed_at = None
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event) -> None:
        start = self._pressed_at
        if (start is None or not event.buttons() & Qt.LeftButton
                or (event.position().toPoint() - start).manhattanLength()
                < QApplication.startDragDistance()):
            super().mouseMoveEvent(event)
            return
        self._pressed_at = None
        self.setDown(False)  # this was a drag, not a click
        drag = QDrag(self)
        drag.setMimeData(self.drag_data())
        picture = QPixmap(self.size() * self.devicePixelRatioF())
        picture.setDevicePixelRatio(self.devicePixelRatioF())
        picture.fill(Qt.transparent)
        painter = QPainter(picture)
        painter.setOpacity(0.8)
        painter.drawPixmap(0, 0, self.grab())
        painter.end()
        drag.setPixmap(picture)
        drag.setHotSpot(start)
        drag.exec(Qt.MoveAction)

    def drag_data(self) -> QMimeData:
        data = QMimeData()
        data.setData(KEY_MIME, self.name.encode("ascii"))
        return data

    def _dragged(self, event) -> str:
        """The other key being dragged over this one, or ''."""
        name = bytes(event.mimeData().data(KEY_MIME)).decode("ascii", "replace")
        return name if name in gm.KEY_NAMES and name != self.name else ""

    def _set_drop_target(self, on: bool) -> None:
        if on != self.drop_target:
            self.drop_target = on
            self.update()

    def dragEnterEvent(self, event) -> None:
        if self._dragged(event):
            self._set_drop_target(True)
            event.acceptProposedAction()

    def dragLeaveEvent(self, _event) -> None:
        self._set_drop_target(False)

    def dropEvent(self, event) -> None:
        self._set_drop_target(False)
        name = self._dragged(event)
        if name:
            event.acceptProposedAction()
            self.dropped.emit(name)

    def keyPressEvent(self, event) -> None:
        arrows = {Qt.Key_Left: (0, -1), Qt.Key_Right: (0, 1), Qt.Key_Up: (-1, 0),
                  Qt.Key_Down: (1, 0)}
        key = event.key()
        if key in arrows:
            self.step.emit(*arrows[key])
        elif key in (Qt.Key_Home, Qt.Key_End):
            self.jump.emit(1 if key == Qt.Key_Home else gm.KEY_COUNT)
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            self.click()
        elif key == Qt.Key_Delete:
            self.remove_requested.emit()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _event) -> None:
        t = self.theme
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        outer = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        body = outer.adjusted(3, 3, -3, -3) if self.selected else outer.adjusted(1, 1, -1, -1)
        fill = QColor(self.fill) if self.fill else t.color("unset_bg")
        painter.setPen(Qt.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(body, 7, 7)
        painter.setBrush(Qt.NoBrush)
        if self.selected:
            painter.setPen(QPen(t.color("accent"), 2.5))
            painter.drawRoundedRect(outer, 9, 9)
        elif self.underMouse():
            painter.setPen(QPen(t.color("ring"), 1.5))
            painter.drawRoundedRect(outer, 8, 8)
        ink = QColor(self.text_color or t.p["unset_fg"])
        if self.drop_target:
            painter.setPen(QPen(t.color("focus"), 2.5, Qt.DashLine))
            painter.drawRoundedRect(outer, 9, 9)
        if self.hasFocus() and self._keyboard:
            painter.setPen(QPen(ink, 1, Qt.DotLine))
            painter.drawRoundedRect(body.adjusted(3, 3, -3, -3), 5, 5)

        area = body.adjusted(6, 4, -6, -4)
        base = self.font()
        bold, small, tag = QFont(base), QFont(base), QFont(base)
        bold.setBold(True)
        small.setPointSizeF(8)
        tag.setPointSizeF(8)
        tag.setItalic(not self.strong_tag)
        tag.setBold(self.strong_tag)
        painter.setPen(ink)
        y = area.top()
        for text, font in ((self.title, bold), (self.label or "(no label)", base),
                           (self.trigger, small), (self.summary, small)):
            metrics = QFontMetricsF(font)
            if font is not bold and y + metrics.height() > body.bottom():
                break  # a small tile shows what fits; the tooltip has the rest
            painter.setFont(font)
            painter.drawText(QRectF(area.left(), y, area.width(), metrics.height()),
                             Qt.AlignLeft | Qt.AlignVCenter,
                             metrics.elidedText(text, Qt.ElideRight, area.width()))
            if font is bold and self.tag:
                used = metrics.horizontalAdvance(text) + 6
                if QFontMetricsF(tag).horizontalAdvance(self.tag) <= area.width() - used:
                    painter.setFont(tag)
                    painter.drawText(QRectF(area.left(), y, area.width(), metrics.height()),
                                     Qt.AlignRight | Qt.AlignVCenter, self.tag)
            y += metrics.height() + 1


# ---- the monitor and tile map -------------------------------------------------


class LayoutView(QWidget):
    """Monitors and their FancyZones tiles; tiles are picked by click or keyboard.

    `on_pick(key)`, `on_move(direction)` and `on_focus()` report input; `on_step(+-1)`
    returns False at either end so Tab can leave the view. Supports mousewheel zoom
    and drag panning when zoomed in. Dragging a tile that has a program onto another
    editable tile calls `on_drop(source, target, copy)` (copy: Ctrl held); Esc cancels.
    """

    def __init__(self, theme: Theme, on_pick, on_move, on_step, on_focus, on_drop=None):
        super().__init__()
        self.theme = theme
        self.on_pick, self.on_move = on_pick, on_move
        self.on_step, self.on_focus = on_step, on_focus
        self.on_drop = on_drop
        self._drag_src = None  # tile under the press that could be dragged
        self._dragging = False
        self._drag_pos: QPointF | None = None
        self._drop_key = None  # where a drop would land
        self._drag_copy = False
        self.monitors: list[dict] = []
        self.assignments: dict[str, dict[int, str]] = {}
        self.low: dict[str, set[int]] = {}  # tiles with a low-priority program
        self.selected = None
        self.message = ""
        self.tiles: list = []  # [(key, (x1, y1, x2, y2))]
        self.meta: dict = {}
        self.zoom_level = 1.0
        self.pan_offset = (0.0, 0.0)
        self._press_pos: QPointF | None = None
        self._press_btn = None
        self._panning = False
        self._pan_start = (0.0, 0.0)
        self._reset_rect: QRectF | None = None
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(200, 140)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_content(self, monitors, assignments, selected, message="", low=None) -> None:
        prev_selected = self.selected
        self.monitors, self.assignments, self.low = monitors, assignments, low or {}
        self.selected, self.message = selected, message
        if not monitors:
            self.zoom_level, self.pan_offset = 1.0, (0.0, 0.0)
        self.relayout()
        if selected != prev_selected and self.zoom_level > 1.0:
            self._ensure_selected_visible()
        self.update()

    def reset_zoom(self) -> None:
        self.zoom_level = 1.0
        self.pan_offset = (0.0, 0.0)
        self.relayout()
        self.update()

    def _transform(self):
        rects = [m["rect"] for m in self.monitors]
        w, h = max(self.width(), 50), max(self.height(), 50)
        self.pan_offset = gm.clamp_pan(rects, w, h, 12.0, self.zoom_level, self.pan_offset)
        return gm.view_transform(rects, w, h, 12.0, self.zoom_level, self.pan_offset)

    def _ensure_selected_visible(self) -> None:
        """Nudge pan if the selected tile fell off-screen while zoomed in (e.g. keyboard nav)."""
        rect = dict(self.tiles).get(self.selected)
        if not rect or not self.monitors:
            return
        x1, y1, x2, y2 = rect
        pad = 12.0
        dx = dy = 0.0
        if x1 < pad:
            dx = pad - x1
        elif x2 > self.width() - pad:
            dx = (self.width() - pad) - x2
        if y1 < pad:
            dy = pad - y1
        elif y2 > self.height() - pad:
            dy = (self.height() - pad) - y2
        if dx or dy:
            rects = [m["rect"] for m in self.monitors]
            self.pan_offset = gm.pan_by(rects, max(self.width(), 50), max(self.height(), 50),
                                        12.0, self.zoom_level, self.pan_offset, dx, dy)
            self.relayout()

    def relayout(self) -> None:
        self.tiles, self.meta = [], {}
        if not self.monitors:
            return
        tf = self._transform()
        for mon in self.monitors:
            assign = self.assignments.get(mon["name"], {})
            low = self.low.get(mon["name"], set())
            for i, zone in enumerate(mon["zones"]):
                x1, y1, x2, y2 = gm.to_canvas(zone, tf)
                x1, y1, x2, y2 = x1 + 1, y1 + 1, x2 - 1, y2 - 1
                x2, y2 = max(x1, x2), max(y1, y2)
                key = (mon["name"], i)
                self.tiles.append((key, (x1, y1, x2, y2)))
                self.meta[key] = {"mon": mon, "idx": i, "program": assign.get(i),
                                  "priority": "low" if i in low and assign.get(i) else "normal",
                                  "editable": gm.monitor_editable(mon), "zone": zone}

    def resizeEvent(self, event) -> None:
        self.relayout()
        super().resizeEvent(event)

    def tooltip_for(self, key) -> str:
        meta = self.meta.get(key)
        if not meta:
            return ""
        z = meta["zone"]
        text = (f"{meta['mon']['name']}, tile {meta['idx'] + 1}\n"
                f"Program: {meta['program'] or gm.ANY_PROGRAM}"
                + (" (low priority: may be covered)" if meta["priority"] == "low" else "") + "\n"
                f"{int(z[2] - z[0])} x {int(z[3] - z[1])} px")
        return text if meta["editable"] else text + "\nIgnored: not editable"

    def event(self, event) -> bool:
        kind = event.type()
        if kind == QEvent.ToolTip:
            pos = event.pos()
            if self._reset_rect and self._reset_rect.contains(QPointF(pos)):
                QToolTip.showText(event.globalPos(), "Reset zoom to fit all monitors", self)
            else:
                text = self.tooltip_for(gm.hit_tile(self.tiles, pos.x(), pos.y()))
                if text:
                    QToolTip.showText(event.globalPos(), text, self)
                else:
                    QToolTip.hideText()
            return True
        if kind == QEvent.KeyPress and event.key() in (Qt.Key_Tab, Qt.Key_Backtab):
            if self.on_step(1 if event.key() == Qt.Key_Tab else -1):
                return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        arrows = {Qt.Key_Left: "left", Qt.Key_Right: "right", Qt.Key_Up: "up", Qt.Key_Down: "down"}
        if self._dragging and event.key() == Qt.Key_Escape:
            self._end_drag()
            self._update_cursor(self._drag_pos)
        elif self._dragging and event.key() == Qt.Key_Control:
            self._drag_to(self._drag_pos, True)
        elif event.key() in arrows:
            self.on_move(arrows[event.key()])
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        if self._dragging and event.key() == Qt.Key_Control:
            self._drag_to(self._drag_pos, False)
        else:
            super().keyReleaseEvent(event)

    # -- dragging a tile's program onto another tile

    def _draggable(self, key) -> bool:
        meta = self.meta.get(key)
        return bool(self.on_drop and meta and meta["editable"] and meta["program"])

    def _drop_target(self, pos: QPointF):
        key = gm.hit_tile(self.tiles, pos.x(), pos.y())
        meta = self.meta.get(key)
        return key if meta and meta["editable"] and key != self._drag_src else None

    def _drag_to(self, pos: QPointF, copy: bool) -> None:
        self._dragging, self._drag_pos, self._drag_copy = True, pos, copy
        self._drop_key = self._drop_target(pos)
        self.update()

    def _end_drag(self) -> None:
        self._drag_src, self._dragging, self._drop_key = None, False, None
        self.update()

    def _update_cursor(self, pos: QPointF | None = None) -> None:
        if self._dragging:
            self.setCursor(Qt.ForbiddenCursor if self._drop_key is None else
                           Qt.DragCopyCursor if self._drag_copy else Qt.DragMoveCursor)
        elif self._panning:
            self.setCursor(Qt.ClosedHandCursor)
        elif pos is not None and self._reset_rect and self._reset_rect.contains(pos):
            self.setCursor(Qt.PointingHandCursor)
        elif pos is not None and gm.hit_tile(self.tiles, pos.x(), pos.y()) is not None:
            self.setCursor(Qt.PointingHandCursor)
        elif self.zoom_level > 1.01:
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.unsetCursor()

    def wheelEvent(self, event) -> None:
        if not self.monitors:
            event.ignore()
            return
        angle = event.angleDelta().y()
        pixels = event.pixelDelta().y()
        steps = angle / 120.0 if angle else (pixels / 40.0 if pixels else 0.0)
        if not steps:
            super().wheelEvent(event)
            return
        pos = event.position()
        rects = [m["rect"] for m in self.monitors]
        self.zoom_level, self.pan_offset = gm.zoom_at(
            rects, max(self.width(), 50), max(self.height(), 50), 12.0,
            self.zoom_level, self.pan_offset, pos.x(), pos.y(), 1.2 ** steps)
        self.relayout()
        self._update_cursor(pos)
        self.update()
        event.accept()

    def mousePressEvent(self, event) -> None:
        pos = event.position()
        if event.button() == Qt.LeftButton and self._reset_rect and self._reset_rect.contains(pos):
            self.reset_zoom()
            self._update_cursor(pos)
            return
        if self._dragging:  # a drag whose release never came
            self._end_drag()
        if event.button() in (Qt.LeftButton, Qt.MiddleButton):
            self._press_pos = pos
            self._press_btn = event.button()
            self._panning = False
            self._pan_start = self.pan_offset
            self._drag_src = None
            if event.button() == Qt.LeftButton:
                key = gm.hit_tile(self.tiles, pos.x(), pos.y())
                if key and self.zoom_level <= 1.0:
                    self.on_pick(key)
                if self._draggable(key):
                    self._drag_src = key

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        if (self._drag_src is not None and self._press_pos is not None
                and self._press_btn == Qt.LeftButton and event.buttons() & Qt.LeftButton
                and (self._dragging or (pos - self._press_pos).manhattanLength()
                     >= QApplication.startDragDistance())):
            self._drag_to(pos, bool(event.modifiers() & Qt.ControlModifier))
            self._update_cursor(pos)
            return
        can_pan = (self._press_pos is not None and self.zoom_level > 1.0
                   and self._press_btn in (Qt.LeftButton, Qt.MiddleButton)
                   and bool(event.buttons() & self._press_btn))
        if can_pan:
            delta = pos - self._press_pos
            if not self._panning and delta.manhattanLength() >= QApplication.startDragDistance():
                self._panning = True
            if self._panning and self.monitors:
                rects = [m["rect"] for m in self.monitors]
                self.pan_offset = gm.pan_by(
                    rects, max(self.width(), 50), max(self.height(), 50), 12.0,
                    self.zoom_level, self._pan_start, delta.x(), delta.y())
                self.relayout()
                self.update()
        self._update_cursor(pos)

    def mouseReleaseEvent(self, event) -> None:
        pos = event.position()
        was_panning = self._panning
        btn = self._press_btn
        self._press_pos = None
        self._press_btn = None
        self._panning = False
        if self._dragging:
            src, copy = self._drag_src, bool(event.modifiers() & Qt.ControlModifier)
            dst = self._drop_target(pos)
            self._end_drag()
            if dst is not None:
                self.on_drop(src, dst, copy)
            self._update_cursor(pos)
            return
        self._drag_src = None
        if not was_panning and btn == Qt.LeftButton and event.button() == Qt.LeftButton and self.zoom_level > 1.0:
            key = gm.hit_tile(self.tiles, pos.x(), pos.y())
            if key:
                self.on_pick(key)
        self._update_cursor(pos)

    def mouseDoubleClickEvent(self, event) -> None:
        if (event.button() == Qt.LeftButton and self.zoom_level > 1.0
                and gm.hit_tile(self.tiles, event.position().x(), event.position().y()) is None):
            self.reset_zoom()
            self._update_cursor(event.position())

    def leaveEvent(self, event) -> None:
        if not (self._panning or self._dragging):
            self.unsetCursor()
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        self.on_focus()
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:
        self.update()
        super().focusOutEvent(event)

    def paintEvent(self, _event) -> None:
        t = self.theme
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._reset_rect = None
        if not self.monitors:
            painter.setPen(t.color("muted"))
            painter.drawText(self.rect(), Qt.AlignCenter, self.message)
            return
        base = self.font()
        bold, small = QFont(base), QFont(base)
        bold.setBold(True)
        small.setPointSizeF(8)
        metrics = QFontMetricsF(small)
        line = metrics.height()
        header = line + 6
        tf = self._transform()
        rects = dict(self.tiles)
        shown: dict = {}  # tile -> the part drawn, below its monitor's title

        def text(rect: QRectF, value: str, font: QFont, align=Qt.AlignCenter) -> None:
            painter.setFont(font)
            painter.drawText(rect, align, QFontMetricsF(font).elidedText(
                value, Qt.ElideRight, rect.width()))

        for mon in self.monitors:
            x1, y1, x2, y2 = gm.to_canvas(mon["rect"], tf)
            frame = QRectF(x1, y1, x2 - x1, y2 - y1)
            ignored = mon["ignored"] or not mon["managed"]
            painter.setBrush(t.color("bg" if ignored else "tab"))
            painter.setPen(QPen(t.color("thumb"), 1.5, Qt.DashLine if ignored else Qt.SolidLine))
            painter.drawRoundedRect(frame, 5, 5)
            titled = frame.width() >= 30 and frame.height() > header * 2
            top = frame.top() + header if titled else frame.top()
            for i in range(len(mon["zones"])):
                key = (mon["name"], i)
                a = rects[key]
                tile = QRectF(a[0], a[1], a[2] - a[0], a[3] - a[1])
                if tile.top() < top < tile.bottom():
                    tile.setTop(top)
                shown[key] = tile
                program = self.meta[key]["program"]
                if ignored:
                    fill, ink = "field_disabled", "disabled"
                elif program:
                    fill, ink = "select_bg", "select_fg"
                else:
                    fill, ink = "field", "fg"
                painter.setBrush(t.color(fill))
                painter.setPen(QPen(t.color("thumb"), 1, Qt.DashLine if ignored else Qt.SolidLine))
                painter.drawRoundedRect(tile, 4, 4)
                if tile.width() < 14 or tile.height() < line:
                    continue
                painter.setPen(t.color(ink))
                inner = tile.adjusted(3, 0, -3, 0)
                label = program or "Any"
                if self.meta[key]["priority"] == "low":
                    label += " (low)"
                if tile.height() >= 2 * line + 4:
                    middle = inner.center().y()
                    text(QRectF(inner.left(), middle - line - 1, inner.width(), line + 1),
                         str(i + 1), bold)
                    text(QRectF(inner.left(), middle, inner.width(), line), label, small)
                else:
                    text(inner, f"{i + 1} {label}", small)
            # monitor title over the top edge
            title = (f"{mon['name']} - {mon['title']}" if mon["title"] != mon["name"]
                     else mon["name"])
            if mon["layout"]:
                title += f" - {mon['layout']}"
            if ignored:
                title += " - Ignored" if mon["ignored"] else " - Not managed"
            if titled:
                band = QRectF(frame.left() + 1, frame.top() + 1, frame.width() - 2, header - 2)
                painter.setPen(t.color("disabled" if ignored else "tab_fg"))
                text(band.adjusted(4, 0, -4, 0), title, small, Qt.AlignLeft | Qt.AlignVCenter)
            if not mon["zones"]:
                painter.setPen(t.color("disabled" if ignored else "muted"))
                text(frame.adjusted(4, 0, -4, 0), "No tiles (no FancyZones layout)", small)
        if self.selected in shown:
            tile = shown[self.selected]
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(t.color("accent"), 3))
            painter.drawRoundedRect(tile, 4, 4)
            if self.hasFocus():
                painter.setPen(QPen(t.color("focus"), 1, Qt.DotLine))
                painter.drawRoundedRect(tile.adjusted(4, 4, -4, -4), 3, 3)
        if self._dragging:
            self._paint_drag(painter, shown, small)
        if self.zoom_level > 1.01:
            badge_text = f"{self.zoom_level:.1f}\u00d7 \u00b7 Reset"
            bw = metrics.horizontalAdvance(badge_text) + 14
            bh = line + 6
            badge = QRectF(self.width() - bw - 6, self.height() - bh - 6, bw, bh)
            self._reset_rect = badge
            painter.setBrush(t.color("tooltip_bg"))
            painter.setPen(QPen(t.color("thumb"), 1))
            painter.drawRoundedRect(badge, 4, 4)
            painter.setPen(t.color("tooltip_fg"))
            painter.setFont(small)
            painter.drawText(badge, Qt.AlignCenter, badge_text)

    def drag_label(self) -> str:
        """What dropping here would do, shown next to the pointer."""
        program = self.meta[self._drag_src]["program"]
        target = self.meta.get(self._drop_key)
        if target is None:
            return program
        if self._drag_copy:
            return f"{program}: copy to tile {target['idx'] + 1}"
        if target["program"]:
            return f"{program}: swap with {target['program']}"
        return f"{program}: move to tile {target['idx'] + 1}"

    def _paint_drag(self, painter: QPainter, shown: dict, font: QFont) -> None:
        t = self.theme
        painter.setBrush(Qt.NoBrush)
        if self._drag_src in shown:
            painter.setPen(QPen(t.color("muted"), 2, Qt.DotLine))
            painter.drawRoundedRect(shown[self._drag_src].adjusted(2, 2, -2, -2), 3, 3)
        if self._drop_key in shown:
            painter.setPen(QPen(t.color("focus"), 2.5, Qt.DashLine))
            painter.drawRoundedRect(shown[self._drop_key].adjusted(1, 1, -1, -1), 4, 4)
        if self._drag_pos is None or self._drag_src not in self.meta:
            return
        metrics = QFontMetricsF(font)
        text = self.drag_label()
        w = min(metrics.horizontalAdvance(text) + 14, max(40.0, self.width() - 8.0))
        h = metrics.height() + 6
        x = min(max(4.0, self._drag_pos.x() + 14), self.width() - w - 4)
        y = min(max(4.0, self._drag_pos.y() + 16), self.height() - h - 4)
        box = QRectF(x, y, w, h)
        painter.setBrush(t.color("tooltip_bg"))
        painter.setPen(QPen(t.color("thumb"), 1))
        painter.drawRoundedRect(box, 4, 4)
        painter.setPen(t.color("tooltip_fg"))
        painter.setFont(font)
        painter.drawText(box.adjusted(7, 0, -7, 0), Qt.AlignCenter,
                         metrics.elidedText(text, Qt.ElideRight, box.width() - 14))
