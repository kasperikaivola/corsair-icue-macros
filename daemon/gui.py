"""G-key editor: labels, colors, triggers, actions and lighting effects for the K95's G-keys.

    pythonw gui.py [--config PATH] [--smoke]

All config logic lives in gui_model.py; this file is only the Tk front end. Network calls to
the daemon run on worker threads and come back through a queue polled with after().
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, ttk
from tkinter import font as tkfont

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gui_model as gm  # noqa: E402

PREVIEW_MS = 3000
HEALTH_MS = 3000

ICUE_HINT = ("Pressing the G-key runs this directly. If an action is set anywhere for a key, "
             "the daemon takes it over from iCUE.")
APP_DEFAULT = "Everywhere else (default)"

STATE_TEXT = {
    "running": ("Running", "while a task or build is in progress (breathing)"),
    "success": ("Success", "task finished OK"),
    "failed": ("Failed", "task failed"),
    "active": ("Active", "for example a debug session is alive"),
}


# ---- DPI ----------------------------------------------------------------------


def enable_dpi_awareness() -> str:
    """Per-monitor v2 if possible; quietly fall back. Returns what worked (for debugging)."""
    try:
        u = ctypes.windll.user32
        u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        if u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return "per-monitor"
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "system"
    except Exception:  # noqa: BLE001
        return "none"


def window_dpi(root: tk.Misc) -> int:
    try:
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.GetAncestor.restype = ctypes.c_void_p
        u.GetDpiForWindow.argtypes = [ctypes.c_void_p]
        u.GetDpiForWindow.restype = ctypes.c_uint
        hwnd = u.GetAncestor(root.winfo_id(), 2)
        dpi = int(u.GetDpiForWindow(hwnd))
        if dpi >= 48:
            return dpi
    except Exception:  # noqa: BLE001
        pass
    try:
        return int(round(root.winfo_fpixels("1i")))
    except Exception:  # noqa: BLE001
        return 96


# ---- small helpers --------------------------------------------------------------


SMOKE_SNAPSHOT = {
    "monitors": [
        {"name": "DEL4080", "title": "DELL U2713HM", "rect": [-1920, 0, 0, 1080],
         "work": [-1920, 0, 0, 1040], "layout": "Inverse Priority Grid", "layout_id": "{aaa}",
         "zones": [[-1920, 0, -640, 1040], [-640, 0, 0, 520], [-640, 520, 0, 1040]],
         "managed": True, "ignored": False},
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


def smoke_snapshot_provider(_cfg):
    return copy.deepcopy(SMOKE_SNAPSHOT)


def trunc(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def walk(w):
    for c in w.winfo_children():
        yield c
        yield from walk(c)


def set_titlebar_dark(win, dark: bool) -> bool:
    """Dark (or light) title bar via DWM. Attribute 20, or 19 on older Windows 10. Never raises."""
    try:
        win.update_idletasks()
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.GetAncestor.restype = ctypes.c_void_p
        hwnd = u.GetAncestor(win.winfo_id(), 2)
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
                                              ctypes.c_uint]
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def visible_windows_of_process() -> list[str]:
    """Titles of this process's visible top-level windows (used to prove smoke shows none)."""
    found: list[str] = []
    try:
        u = ctypes.windll.user32
        pid = os.getpid()
        proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd, _lp):
            owner = ctypes.c_ulong(0)
            u.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(owner))
            if owner.value == pid and u.IsWindowVisible(ctypes.c_void_p(hwnd)):
                buf = ctypes.create_unicode_buffer(256)
                u.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 256)
                found.append(buf.value or "<untitled>")
            return True

        u.EnumWindows(proc(cb), 0)
    except Exception:  # noqa: BLE001
        pass
    return found


def foreground_is_ours() -> bool:
    """True if this process owns the foreground window (a test window grabbed the focus)."""
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return False
        owner = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        return owner.value == os.getpid()
    except Exception:  # noqa: BLE001
        return False


def restore_foreground(hwnd: int) -> bool:
    """Hand the foreground back to `hwnd` if this process is holding it. Creating a Tk root makes
    Windows activate its (hidden) window for a moment; headless runs give that focus back."""
    try:
        if not hwnd or not foreground_is_ours():
            return False
        u = ctypes.windll.user32
        u.IsWindow.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        return bool(u.IsWindow(hwnd) and u.SetForegroundWindow(hwnd))
    except Exception:  # noqa: BLE001
        return False


def foreground_window() -> int:
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        return int(u.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


class Theme:
    """ttk 'clam' with our own palettes, plus the tk widgets ttk doesn't style."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.mode = "dark"
        self.p = gm.PALETTES["dark"]

    @property
    def dark(self) -> bool:
        return self.mode == "dark"

    def apply(self, mode: str) -> None:
        self.mode = mode if mode in gm.PALETTES else "dark"
        p = self.p = gm.PALETTES[self.mode]
        st = ttk.Style(self.root)
        st.theme_use("clam")
        c, m = st.configure, st.map
        bg, fg, field = p["bg"], p["fg"], p["field"]
        c(".", background=bg, foreground=fg, fieldbackground=field, bordercolor=p["border"],
          lightcolor=bg, darkcolor=bg, troughcolor=p["trough"], focuscolor=p["accent"],
          selectbackground=p["select_bg"], selectforeground=p["select_fg"], insertcolor=fg,
          arrowcolor=fg)
        m(".", foreground=[("disabled", p["disabled"])])
        c("TFrame", background=bg)
        c("TLabel", background=bg, foreground=fg)
        for name, key in (("Muted", "muted"), ("Err", "err"), ("Warn", "warn"), ("Ok", "ok")):
            c(f"{name}.TLabel", background=bg, foreground=p[key])
        c("Title.TLabel", background=bg, foreground=fg, font="gk_title")
        c("TLabelframe", background=bg, bordercolor=p["border"], lightcolor=bg, darkcolor=bg)
        c("TLabelframe.Label", background=bg, foreground=fg)
        c("TSeparator", background=p["border"])
        # buttons
        btn_bg = [("disabled", p["button_disabled"]), ("pressed", p["button_pressed"]),
                  ("active", p["button_hover"])]
        for sty in ("TButton", "TMenubutton"):
            c(sty, background=p["button"], foreground=fg, bordercolor=p["border"],
              lightcolor=p["button"], darkcolor=p["button"], focuscolor=p["accent"],
              padding=(8, 3), anchor="center", relief="flat")
            m(sty, background=btn_bg, lightcolor=btn_bg, darkcolor=btn_bg,
              foreground=[("disabled", p["disabled"])],
              bordercolor=[("disabled", p["border"]), ("focus", p["accent"])])
        # text entry family
        field_bg = [("disabled", p["field_disabled"]), ("invalid", p["err_bg"]),
                    ("readonly", field)]
        edge = [("invalid", p["err"]), ("focus", p["accent"])]
        for sty in ("TEntry", "TCombobox", "TSpinbox"):
            c(sty, fieldbackground=field, foreground=fg, bordercolor=p["border"],
              lightcolor=field, darkcolor=field, insertcolor=fg, arrowcolor=fg,
              background=p["button"], padding=3, selectbackground=p["select_bg"],
              selectforeground=p["select_fg"])
            m(sty, fieldbackground=field_bg, foreground=[("disabled", p["disabled"])],
              bordercolor=edge, lightcolor=edge, darkcolor=edge,
              background=btn_bg, arrowcolor=[("disabled", p["disabled"])],
              selectbackground=[("!focus", p["select_bg"])],
              selectforeground=[("!focus", p["select_fg"])])
        # check and radio buttons
        for sty in ("TCheckbutton", "TRadiobutton"):
            c(sty, background=bg, foreground=fg, indicatorbackground=field,
              indicatorforeground=fg, upperbordercolor=p["border"], lowerbordercolor=p["border"],
              focuscolor=p["accent"])
            m(sty, background=[("active", bg)], foreground=[("disabled", p["disabled"])],
              indicatorbackground=[("disabled", p["field_disabled"]),
                                   ("pressed", p["button_pressed"]),
                                   ("active", p["button_hover"])],
              indicatorforeground=[("disabled", p["disabled"])])
        # notebook tabs
        c("TNotebook", background=bg, bordercolor=p["border"], lightcolor=bg, darkcolor=bg,
          tabmargins=(2, 4, 2, 0))
        c("TNotebook.Tab", background=p["tab"], foreground=p["tab_fg"],
          bordercolor=p["border"], lightcolor=p["tab"], darkcolor=p["tab"], padding=(10, 4))
        sel = [("selected", p["tab_sel"]), ("active", p["tab_hover"])]
        m("TNotebook.Tab", background=sel, lightcolor=sel, darkcolor=sel,
          foreground=[("selected", p["tab_sel_fg"])],
          expand=[("selected", (1, 1, 1, 0))])
        # scrollbars, scales, progress
        thumb = [("disabled", p["trough"]), ("pressed", p["thumb_hover"]),
                 ("active", p["thumb_hover"])]
        for sty in ("Vertical.TScrollbar", "Horizontal.TScrollbar", "TScrollbar"):
            c(sty, background=p["thumb"], troughcolor=p["trough"], bordercolor=p["trough"],
              lightcolor=p["thumb"], darkcolor=p["thumb"], arrowcolor=fg, gripcount=0)
            m(sty, background=thumb, lightcolor=thumb, darkcolor=thumb,
              arrowcolor=[("disabled", p["disabled"])])
        for sty in ("Horizontal.TScale", "Vertical.TScale", "TScale"):
            c(sty, background=p["button"], troughcolor=p["trough"], bordercolor=p["border"],
              lightcolor=p["button"], darkcolor=p["button"])
            m(sty, background=[("active", p["button_hover"])])
        c("TProgressbar", background=p["accent"], troughcolor=p["trough"],
          bordercolor=p["border"], lightcolor=p["accent"], darkcolor=p["accent"])
        c("TPanedwindow", background=bg)
        c("Treeview", background=field, fieldbackground=field, foreground=fg,
          bordercolor=p["border"])
        m("Treeview", background=[("selected", p["select_bg"])],
          foreground=[("selected", p["select_fg"])])
        self._options()
        self.recolor()
        self.titlebars()

    def _options(self) -> None:
        p, add = self.p, self.root.option_add

        def opt(pattern, value):
            add(pattern, value, 80)
        for cls in ("Text", "Listbox", "TCombobox*Listbox"):
            opt(f"*{cls}.background", p["field"])
            opt(f"*{cls}.foreground", p["fg"])
            opt(f"*{cls}.selectBackground", p["select_bg"])
            opt(f"*{cls}.selectForeground", p["select_fg"])
            opt(f"*{cls}.highlightBackground", p["border"])
            opt(f"*{cls}.highlightColor", p["accent"])
            opt(f"*{cls}.relief", "flat")
        opt("*Text.insertBackground", p["fg"])
        opt("*Text.highlightThickness", 1)
        opt("*TCombobox*Listbox.highlightThickness", 0)
        for key in ("Menu",):
            opt(f"*{key}.background", p["button"])
            opt(f"*{key}.foreground", p["fg"])
            opt(f"*{key}.activeBackground", p["select_bg"])
            opt(f"*{key}.activeForeground", p["select_fg"])
            opt(f"*{key}.disabledForeground", p["disabled"])
            opt(f"*{key}.relief", "flat")
            opt(f"*{key}.borderWidth", 0)
        opt("*Toplevel.background", p["bg"])
        opt("*Frame.background", p["bg"])
        opt("*Label.background", p["bg"])
        opt("*Label.foreground", p["fg"])
        opt("*Canvas.highlightColor", p["accent"])

    def recolor(self) -> None:
        """Re-apply colors to tk widgets that already exist (option_add only affects new ones)."""
        p = self.p
        self.root.configure(background=p["bg"])
        for w in walk(self.root):
            if getattr(w, "_skip", False):
                continue
            cls = w.winfo_class()
            try:
                if cls in ("Frame", "Toplevel"):
                    w.configure(background=p["bg"])
                elif cls == "Label":
                    w.configure(background=p["bg"], foreground=p["fg"])
                elif cls == "Text":
                    w.configure(background=p["field"], foreground=p["fg"],
                                insertbackground=p["fg"], selectbackground=p["select_bg"],
                                selectforeground=p["select_fg"],
                                highlightbackground=p["border"], highlightcolor=p["accent"])
                elif cls == "Listbox":
                    w.configure(background=p["field"], foreground=p["fg"],
                                selectbackground=p["select_bg"], selectforeground=p["select_fg"])
                elif cls == "Menu":
                    w.configure(background=p["button"], foreground=p["fg"],
                                activebackground=p["select_bg"], activeforeground=p["select_fg"])
                elif cls == "TCombobox":
                    self.recolor_popdown(w)
            except tk.TclError:
                pass

    def recolor_popdown(self, cb) -> None:
        """The combobox drop-down list is a separate toplevel created on first use."""
        p = self.p
        try:
            pop = str(self.root.tk.call("ttk::combobox::PopdownWindow", str(cb)))
            self.root.tk.call(pop, "configure", "-background", p["border"])
            lb = pop + ".f.l"
            self.root.tk.call(lb, "configure", "-background", p["field"], "-foreground",
                              p["fg"], "-selectbackground", p["select_bg"],
                              "-selectforeground", p["select_fg"], "-highlightthickness", 0)
        except tk.TclError:
            pass

    def titlebars(self) -> None:
        set_titlebar_dark(self.root, self.dark)
        for w in walk(self.root):
            if w.winfo_class() == "Toplevel" and not getattr(w, "_skip", False):
                set_titlebar_dark(w, self.dark)

    def style_toplevel(self, win) -> None:
        win.configure(background=self.p["bg"])
        set_titlebar_dark(win, self.dark)


class Tooltip:
    """Small hover hint. Never takes focus; text is looked up when it is about to show."""

    def __init__(self, theme: Theme, widget, text_fn, delay: int = 600):
        self.theme, self.widget, self.text_fn, self.delay = theme, widget, text_fn, delay
        self.tip = None
        self.job = None
        if widget is not None:
            widget.bind("<Enter>", self._enter, add="+")
            widget.bind("<Leave>", self.hide, add="+")
            widget.bind("<ButtonPress>", self.hide, add="+")

    def _enter(self, e=None) -> None:
        self.hide()
        self.job = self.widget.after(self.delay, self._show_widget)

    def _show_widget(self) -> None:
        text = self.text_fn() if self.text_fn else ""
        if text:
            w = self.widget
            self.show_text(w.winfo_rootx() + 8, w.winfo_rooty() + w.winfo_height() + 4, text)

    def show_text(self, x: int, y: int, text: str) -> None:
        self.hide()
        p = self.theme.p
        tip = tk.Toplevel(self.widget)
        tip._skip = True
        tip.wm_overrideredirect(True)
        tip.configure(background=p["border"])
        lbl = tk.Label(tip, text=text, justify="left", background=p["tooltip_bg"],
                       foreground=p["tooltip_fg"], padx=6, pady=3, wraplength=360)
        lbl._skip = True
        lbl.pack(padx=1, pady=1)
        tip.wm_geometry(f"+{x}+{y}")
        self.tip = tip

    def hide(self, e=None) -> None:
        if self.job:
            try:
                self.widget.after_cancel(self.job)
            except tk.TclError:
                pass
            self.job = None
        if self.tip:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None


class RealDialogs:
    """Modal dialogs. Nothing here runs in smoke mode unless `headless` (then every dialog is
    withdrawn and driven by `self.driver`, so it never appears or takes focus)."""

    def __init__(self, app: "App", headless: bool = False):
        self.app, self.headless = app, headless
        self.driver = None  # headless only: called once with the dialog

    @property
    def root(self):
        return self.app.root

    # native boxes (the system draws them)
    def error(self, title, msg):
        messagebox.showerror(title, msg, parent=self.root)

    def warning(self, title, msg):
        messagebox.showwarning(title, msg, parent=self.root)

    def yesno(self, title, msg) -> bool:
        return bool(messagebox.askyesno(title, msg, parent=self.root))

    def yesnocancel(self, title, msg):
        return messagebox.askyesnocancel(title, msg, parent=self.root)

    def askcolor(self, initial: str, title: str):
        return colorchooser.askcolor(color=initial, parent=self.root, title=title)[1]

    def openfile(self, title, filetypes=None) -> str:
        kw = {"filetypes": filetypes} if filetypes else {}
        return filedialog.askopenfilename(parent=self.root, title=title, **kw)

    def opendir(self, title) -> str:
        return filedialog.askdirectory(parent=self.root, title=title)

    # our own dialogs
    def _make(self, title: str):
        app = self.app
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        app.theme.style_toplevel(dlg)
        body = ttk.Frame(dlg, padding=app.px(14))
        body.pack()
        return dlg, body

    def _run(self, dlg) -> None:
        app = self.app
        dlg.update_idletasks()
        if self.headless:
            dlg.after(20, self._drive, dlg)  # stays withdrawn
        else:
            x = self.root.winfo_rootx() + max(
                0, (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2)
            dlg.geometry(f"+{x}+{self.root.winfo_rooty() + app.px(120)}")
            dlg.deiconify()
            dlg.wait_visibility()
            dlg.grab_set()
        self.root.wait_window(dlg)

    def _drive(self, dlg) -> None:
        fn, self.driver = self.driver, None
        try:
            if fn:
                fn(dlg)
        finally:
            if dlg.winfo_exists():
                dlg.destroy()

    def choice(self, title, message, buttons, default):
        app = self.app
        dlg, body = self._make(title)
        result = [default]
        ttk.Label(body, text=message, wraplength=app.px(420), justify="left").pack(
            anchor="w", pady=(0, app.px(12)))
        row = ttk.Frame(body)
        row.pack(anchor="e")
        for text, value in buttons:
            def pick(v=value):
                result[0] = v
                dlg.destroy()
            b = ttk.Button(row, text=text, command=pick)
            b.pack(side="left", padx=(app.px(6), 0))
            if value == default and not self.headless:
                b.focus_set()
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self._run(dlg)
        return result[0]

    def text(self, title, message, initial=""):
        app = self.app
        dlg, body = self._make(title)
        result: list = [None]
        ttk.Label(body, text=message, wraplength=app.px(380), justify="left").pack(
            anchor="w", pady=(0, app.px(8)))
        var = tk.StringVar(value=initial)
        ent = ttk.Entry(body, textvariable=var, width=40)
        ent.pack(fill="x")
        dlg._entry_var = var

        def ok(_e=None):
            result[0] = var.get()
            dlg.destroy()

        row = ttk.Frame(body)
        row.pack(anchor="e", pady=(app.px(12), 0))
        ok_btn = ttk.Button(row, text="OK", command=ok)
        ok_btn.pack(side="left")
        ttk.Button(row, text="Cancel", command=dlg.destroy).pack(side="left",
                                                                 padx=(app.px(6), 0))
        dlg._ok = ok
        dlg.bind("<Return>", ok)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        if not self.headless:
            dlg.after(50, lambda: (ent.focus_set(), ent.selection_range(0, "end")))
        self._run(dlg)
        return result[0]

    def record(self, title: str):
        app = self.app
        rec = gm.ComboRecorder()
        dlg, body = self._make(title)
        ttk.Label(body, text="Press the key combination now", font=app.f_bold).pack()
        shown = tk.StringVar(value=rec.message)
        ttk.Label(body, textvariable=shown, font=app.f_title, width=34,
                  anchor="center").pack(pady=app.px(10))
        ttk.Label(body, text="Esc on its own cancels. Some combos (Win+L, Ctrl+Alt+Del)\n"
                             "are taken by Windows: type those in instead.",
                  style="Muted.TLabel", justify="center").pack()
        result: list[str] = []

        def press(e):
            if e.keycode == 27 and not rec.held and not (e.state & 0x20005):
                dlg.destroy()
                return "break"
            combo = rec.press(e.keycode, e.state)
            if combo:
                result.append(combo)
                dlg.destroy()
            else:
                shown.set(rec.message)
            return "break"

        def release(e):
            rec.release(e.keycode)
            shown.set(rec.message)
            return "break"

        dlg.bind("<KeyPress>", press)
        dlg.bind("<KeyRelease>", release)
        dlg._press, dlg._release = press, release
        ttk.Button(body, text="Cancel", command=dlg.destroy).pack(pady=(app.px(10), 0))
        if not self.headless:
            dlg.after(50, dlg.focus_set)
        self._run(dlg)
        if result:
            try:
                return gm.normalize_combo(result[0])
            except ValueError:
                return result[0]
        return None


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

    def askcolor(self, initial, title):
        return self._rec("askcolor", initial, title)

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


class App:
    def __init__(self, root: tk.Tk, config_path: str, headless: bool = False,
                 settings_path: str | None = None, dialogs=None, snapshot_provider=None):
        self.root = root
        self.config_path = os.path.abspath(config_path)
        self.smoke = headless  # headless: never show, raise or focus anything
        self.doc: gm.ConfigDoc | None = None
        self.load_error = ""
        self.client = gm.DaemonClient()
        self.selected = "G1"
        self.loading = False
        self.closing = False
        self.invalid: dict[str, str] = {}
        self.daemon_level = "down"
        self.daemon_text = "Checking daemon..."
        self.health_inflight = False
        self.health_seen = False
        self.q: queue.Queue = queue.Queue()
        self.preview_key: str | None = None
        self.preview_timer = None
        self.dpi = 96
        self.dpi_timer = None
        self.cells: dict[str, dict] = {}
        self.action_frames: dict[str, ttk.Frame] = {}
        self.state_vars: dict[str, tk.StringVar] = {}
        self.state_swatches: dict[str, tk.Label] = {}
        self.state_msgs: dict[str, ttk.Label] = {}
        self.state_entries: dict[str, ttk.Entry] = {}
        self.setting_vars: dict[str, tk.StringVar] = {}
        self.setting_msgs: dict[str, ttk.Label] = {}
        self.setting_widgets: dict[str, ttk.Spinbox] = {}
        self.test_note = ""
        self.tidy_note = ""
        self.sel_app: str | None = None
        self.settings_path = settings_path
        self.settings = gm.load_settings(settings_path)
        self.theme = Theme(root)
        self.snapshot: gm.Snapshot | None = None
        self.snap_error = ""
        self.snap_loading = False
        self.sel_tile = None  # (monitor name, zone index)
        self.tiles: list = []
        self.tile_meta: dict = {}
        self.snapshot_provider = snapshot_provider or (
            smoke_snapshot_provider if headless else gm.default_snapshot_provider)
        self.dlg = dialogs or (StubDialogs() if headless else RealDialogs(self))

        root.withdraw()
        self.dpi = window_dpi(root)
        self._init_fonts()
        self.apply_dpi(self.dpi, first=True)
        self.theme.apply("dark" if gm.dark_mode(self.settings) else "light")
        self.try_load()
        self.build()
        self.theme.recolor()
        self.refresh_all()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind_all("<Control-s>", lambda e: (self.save(), "break")[1])
        root.bind("<Configure>", self._on_configure)
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())
        if not headless:
            root.deiconify()
            self.theme.titlebars()
        self.root.after(50, self.pump)
        self.refresh_health()
        self.refresh_snapshot()
        if self.load_error and not headless:
            root.after(200, lambda: self.dlg.error("Can't open the config", self.load_error))

    # ---- fonts / DPI ----------------------------------------------------------

    def _init_fonts(self) -> None:
        self.f_bold = tkfont.Font(name="gk_bold", family="Segoe UI", size=9, weight="bold")
        self.f_small = tkfont.Font(name="gk_small", family="Segoe UI", size=8)
        self.f_title = tkfont.Font(name="gk_title", family="Segoe UI", size=12, weight="bold")
        self.f_ital = tkfont.Font(name="gk_ital", family="Segoe UI", size=8, slant="italic")
        self.f_cell = tkfont.Font(name="gk_cell", family="Segoe UI", size=9)

    def apply_dpi(self, dpi: int, first: bool = False) -> None:
        self.dpi = dpi
        self.root.tk.call("tk", "scaling", dpi / 72.0)
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                     "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"):
            try:
                tkfont.nametofont(name).configure(family="Segoe UI", size=9)
            except tk.TclError:
                pass
        for f, size in ((self.f_bold, 9), (self.f_small, 8), (self.f_title, 12),
                        (self.f_ital, 8), (self.f_cell, 9)):
            f.configure(size=size)
        if not first:
            self.rescale()

    def px(self, n: int) -> int:
        return max(1, round(n * self.dpi / 96))

    def rescale(self) -> None:
        """Re-apply the pixel-based sizes after a DPI change."""
        for lbl in getattr(self, "wrapped", []):
            lbl.configure(wraplength=self.px(lbl._wrap_px))
        self.root.update_idletasks()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        self.root.minsize(w, h)
        if self.root.winfo_width() < w or self.root.winfo_height() < h:
            self.root.geometry(f"{max(w, self.root.winfo_width())}x"
                               f"{max(h, self.root.winfo_height())}")

    def _on_configure(self, e) -> None:
        if e.widget is not self.root or self.closing:
            return
        if self.dpi_timer:
            self.root.after_cancel(self.dpi_timer)
        self.dpi_timer = self.root.after(250, self._check_dpi)

    def _check_dpi(self) -> None:
        self.dpi_timer = None
        if self.closing:
            return
        d = window_dpi(self.root)
        if d != self.dpi:
            self.apply_dpi(d)

    def wrapped_label(self, parent, text="", px=360, **kw):
        lbl = ttk.Label(parent, text=text, wraplength=self.px(px), justify="left", **kw)
        lbl._wrap_px = px
        self.wrapped.append(lbl)
        return lbl

    # ---- loading --------------------------------------------------------------

    def try_load(self) -> None:
        try:
            self.doc = gm.ConfigDoc.load(self.config_path)
            self.load_error = ""
            self.client = self.doc.client()
        except gm.ConfigError as e:
            self.doc = None
            self.load_error = str(e)

    # ---- threading ------------------------------------------------------------

    def bg(self, fn, then=None) -> None:
        def work():
            try:
                r = fn()
            except Exception as e:  # noqa: BLE001
                r = gm.Reply(False, 0, None, f"{type(e).__name__}: {e}")
            self.q.put((then, r))
        threading.Thread(target=work, daemon=True).start()

    def pump(self) -> None:
        if self.closing:
            return
        while True:
            try:
                then, r = self.q.get_nowait()
            except queue.Empty:
                break
            if then:
                try:
                    then(r)
                except tk.TclError:
                    pass
        self.root.after(50, self.pump)

    def refresh_health(self) -> None:
        if self.closing:
            return
        if not self.health_inflight:
            self.health_inflight = True
            client = self.client
            self.bg(client.health, self.on_health)
        self.root.after(HEALTH_MS, self.refresh_health)

    def on_health(self, r: gm.Reply) -> None:
        self.health_inflight = False
        self.health_seen = True
        level, text = gm.describe_health(r)
        changed = (level, text) != (self.daemon_level, self.daemon_text)
        self.daemon_level, self.daemon_text = level, text
        if changed:
            self.update_status()
            self.update_buttons()

    # ---- building the UI ------------------------------------------------------

    def build(self) -> None:
        self.wrapped: list[ttk.Label] = []
        root = self.root
        root.title("G-key editor")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        main = ttk.Frame(root, padding=self.px(8))
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)

        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="ns", padx=(0, self.px(10)))
        self.build_grid(left)

        self.nb = ttk.Notebook(main)
        self.nb.grid(row=0, column=1, sticky="nsew")
        self.tab_key = ttk.Frame(self.nb, padding=self.px(10))
        self.tab_fx = ttk.Frame(self.nb, padding=self.px(10))
        self.nb.add(self.tab_key, text="Key")
        self.nb.add(self.tab_fx, text="Status effects")
        self.tab_layout = ttk.Frame(self.nb, padding=self.px(10))
        self.nb.add(self.tab_layout, text="Window layout")
        self.build_key_tab(self.tab_key)
        self.build_effects_tab(self.tab_fx)
        self.build_layout_tab(self.tab_layout)

        ttk.Separator(root).grid(row=1, column=0, sticky="ew")
        self.build_status(root)
        Tooltip(self.theme, self.test_btn, lambda: self.test_note)
        Tooltip(self.theme, self.preview_btn, lambda: "" if (
            self.doc and self.doc.key_color(self.selected)) else "Set a resting color first.")
        Tooltip(self.theme, self.dark_chk, lambda: "Switch between dark and light.")
        Tooltip(self.theme, self.trigger_entry,
                lambda: "Optional: an extra keyboard shortcut that runs the same action.")
        Tooltip(self.theme, self.preview_tidy_btn, lambda: self.tidy_note)
        Tooltip(self.theme, self.tidy_btn, lambda: self.tidy_note)

    # -- left: keyboard grid
    def build_grid(self, parent) -> None:
        box = ttk.LabelFrame(parent, text="G-keys (left side of the keyboard)",
                             padding=self.px(8))
        box.pack(fill="x")
        for c in range(gm.COLUMNS):
            box.columnconfigure(c, weight=1, uniform="k")
        for name in gm.KEY_NAMES:
            r, c = gm.key_row(name), gm.key_col(name)
            ring = tk.Frame(box, bd=0, highlightthickness=2, takefocus=0, cursor="hand2")
            ring.grid(row=r, column=c, padx=self.px(3), pady=self.px(3), sticky="nsew")
            body = tk.Frame(ring, bd=0)
            body.pack(fill="both", expand=True, padx=self.px(1), pady=self.px(1))
            top = tk.Frame(body)
            top.pack(fill="x")
            num = tk.Label(top, text=name, font=self.f_bold, anchor="w")
            num.pack(side="left")
            tag = tk.Label(top, text="", font=self.f_ital, anchor="e")
            tag.pack(side="right")
            lab = tk.Label(body, text="", font=self.f_cell, anchor="nw", justify="left",
                           width=20, height=1)
            lab.pack(fill="x")
            info = tk.Label(body, text="", font=self.f_small, anchor="nw", justify="left",
                            width=22, height=2)
            info.pack(fill="x")
            self.cells[name] = {"frame": ring, "body": body, "top": top, "num": num,
                                "tag": tag, "lab": lab, "info": info}
            for w in (ring, body, top, num, tag, lab, info):
                w._skip = True  # colored per key, not by the theme
                w.bind("<Button-1>", lambda e, n=name: self.on_cell_click(n))
            ring.bind("<Return>", lambda e, n=name: self.select(n))
            ring.bind("<space>", lambda e, n=name: self.select(n))
            for keysym, d in (("Left", (0, -1)), ("Right", (0, 1)), ("Up", (-1, 0)),
                              ("Down", (1, 0))):
                ring.bind(f"<{keysym}>", lambda e, n=name, d=d: self.move(n, *d))
            ring.bind("<Home>", lambda e: self.select("G1", focus=True))
            ring.bind("<End>", lambda e: self.select("G18", focus=True))

        ops = ttk.LabelFrame(parent, text="Row", padding=self.px(8))
        ops.pack(fill="x", pady=(self.px(8), 0))
        self.row_btn = ttk.Button(ops, text="Apply color to row", command=self.apply_row)
        self.row_btn.pack(fill="x")
        self.row_note = self.wrapped_label(ops, "", px=270, style="Muted.TLabel")
        self.row_note.pack(fill="x", pady=(self.px(4), 0))

    def set_dark(self, on: bool) -> None:
        self.theme.apply("dark" if on else "light")
        self.v_dark.set(bool(on))
        self.settings["dark_mode"] = bool(on)
        gm.save_settings(self.settings_path, self.settings)  # False (ignored) if not writable
        self.refresh_cells()
        self.update_swatch()
        self.update_status()
        self.draw_layout()
        self.update_buttons()

    def on_cell_click(self, name: str) -> None:
        self.select(name, focus=True)

    def move(self, name: str, dr: int, dc: int) -> str:
        r = min(5, max(0, gm.key_row(name) + dr))
        c = min(2, max(0, gm.key_col(name) + dc))
        self.select(f"G{r * gm.COLUMNS + c + 1}", focus=True)
        return "break"

    # -- Key tab
    def build_key_tab(self, tab) -> None:
        tab.columnconfigure(1, weight=1)
        pad = {"padx": (0, self.px(8)), "pady": self.px(3)}
        r = 0
        self.key_title = ttk.Label(tab, text="", style="Title.TLabel")
        self.key_title.grid(row=r, column=0, columnspan=2, sticky="w", pady=(0, self.px(6)))
        r += 1
        self.problem_lbl = self.wrapped_label(tab, "", px=480, style="Err.TLabel")
        self.problem_lbl.grid(row=r, column=0, columnspan=2, sticky="ew")
        r += 1

        ttk.Label(tab, text="Label").grid(row=r, column=0, sticky="w", **pad)
        self.v_label = tk.StringVar()
        ttk.Entry(tab, textvariable=self.v_label).grid(row=r, column=1, sticky="ew", **pad)
        self.v_label.trace_add("write", lambda *a: self.on_label())
        r += 1

        ttk.Label(tab, text="Resting color").grid(row=r, column=0, sticky="w", **pad)
        cf = ttk.Frame(tab)
        cf.grid(row=r, column=1, sticky="w", **pad)
        self.swatch = tk.Label(cf, width=5, relief="sunken", bd=2)
        self.swatch.pack(side="left", padx=(0, self.px(6)))
        self.v_hex = tk.StringVar()
        self.hex_entry = ttk.Entry(cf, textvariable=self.v_hex, width=10)
        self.hex_entry.pack(side="left")
        self.v_hex.trace_add("write", lambda *a: self.on_hex())
        ttk.Button(cf, text="Choose...", command=self.choose_key_color).pack(
            side="left", padx=(self.px(6), 0))
        ttk.Button(cf, text="Use iCUE color", command=lambda: self.v_hex.set("")).pack(
            side="left", padx=(self.px(6), 0))
        r += 1
        self.color_note = ttk.Label(tab, text="", style="Muted.TLabel")
        self.color_note.grid(row=r, column=1, sticky="w")
        r += 1

        ttk.Label(tab, text="Extra keyboard shortcut (optional)", wraplength=self.px(110)).grid(row=r, column=0, sticky="w", **pad)
        tf = ttk.Frame(tab)
        tf.grid(row=r, column=1, sticky="ew", **pad)
        tf.columnconfigure(0, weight=1)
        self.v_trigger = tk.StringVar()
        self.trigger_entry = ttk.Entry(tf, textvariable=self.v_trigger)
        self.trigger_entry.grid(row=0, column=0, sticky="ew")
        self.v_trigger.trace_add("write", lambda *a: self.on_trigger())
        self.trigger_entry.bind("<FocusIn>", lambda e: setattr(self, "_trig_in",
                                                               self.v_trigger.get()))
        self.trigger_entry.bind("<FocusOut>", lambda e: self.normalize_trigger())
        ttk.Button(tf, text="Record...", command=self.record_trigger).grid(
            row=0, column=1, padx=(self.px(6), 0))
        r += 1
        self.trigger_note = self.wrapped_label(tab, "", px=480, style="Muted.TLabel")
        self.trigger_note.grid(row=r, column=1, sticky="ew")
        r += 1
        self.hint_lbl = self.wrapped_label(tab, ICUE_HINT, px=480, style="Muted.TLabel")
        self.hint_lbl.grid(row=r, column=0, columnspan=2, sticky="ew", pady=(self.px(4), 0))
        r += 1
        ttk.Separator(tab).grid(row=r, column=0, columnspan=2, sticky="ew", pady=self.px(8))
        r += 1

        ttk.Label(tab, text="When the focused app is").grid(row=r, column=0, sticky="w", **pad)
        af = ttk.Frame(tab)
        af.grid(row=r, column=1, sticky="ew", **pad)
        af.columnconfigure(0, weight=1)
        self.v_app = tk.StringVar(value=APP_DEFAULT)
        self.app_box = ttk.Combobox(af, textvariable=self.v_app, state="readonly",
                                    values=[APP_DEFAULT])
        self.app_box.grid(row=0, column=0, sticky="ew")
        self.app_box.bind("<<ComboboxSelected>>", lambda e: self.on_app_selected())
        self.app_add_btn = ttk.Button(af, text="Add app...", command=self.add_app)
        self.app_add_btn.grid(row=0, column=1, padx=(self.px(6), 0))
        self.app_remove_btn = ttk.Button(af, text="Remove app", command=self.remove_app)
        self.app_remove_btn.grid(row=0, column=2, padx=(self.px(4), 0))
        r += 1
        ttk.Label(tab, text="Action").grid(row=r, column=0, sticky="w", **pad)
        self.v_type = tk.StringVar()
        self.type_box = ttk.Combobox(tab, textvariable=self.v_type, state="readonly",
                                     values=[gm.ACTION_LABELS[t] for t in gm.ACTION_TYPES])
        self.type_box.grid(row=r, column=1, sticky="ew", **pad)
        self.type_box.bind("<<ComboboxSelected>>", lambda e: self.on_type_selected())
        r += 1

        self.detail = ttk.Frame(tab)
        self.detail.grid(row=r, column=0, columnspan=2, sticky="ew")
        self.detail.columnconfigure(0, weight=1)
        self.build_action_frames(self.detail)
        r += 1

        ttk.Separator(tab).grid(row=r, column=0, columnspan=2, sticky="ew", pady=self.px(8))
        r += 1
        bf = ttk.Frame(tab)
        bf.grid(row=r, column=0, columnspan=2, sticky="ew")
        self.test_btn = ttk.Button(bf, text="Test macro", command=self.test_macro)
        self.test_btn.pack(side="left")
        self.preview_btn = ttk.Button(bf, text="Preview on keyboard", command=self.preview_key_color)
        self.preview_btn.pack(side="left", padx=(self.px(8), 0))
        r += 1
        self.test_msg = self.wrapped_label(tab, "", px=480, style="Muted.TLabel")
        self.test_msg.grid(row=r, column=0, columnspan=2, sticky="ew", pady=(self.px(4), 0))

    def build_action_frames(self, parent) -> None:
        pad = {"padx": (0, self.px(8)), "pady": self.px(3)}
        # none
        f = ttk.Frame(parent)
        self.wrapped_label(f, "The key does nothing here (when the daemon has taken it over from iCUE).", px=480,
                           style="Muted.TLabel").grid(sticky="w")
        self.action_frames["none"] = f
        # arrange
        f = ttk.Frame(parent)
        self.wrapped_label(f, "Tidies every window so all are visible, moving as few as "
                              "possible. Zones and rules live in config.json under 'arrange'.",
                           px=480, style="Muted.TLabel").grid(sticky="w")
        self.action_frames["arrange"] = f
        # keys
        f = ttk.Frame(parent)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Send keys").grid(row=0, column=0, sticky="w", **pad)
        self.v_keys = tk.StringVar()
        ke = ttk.Entry(f, textvariable=self.v_keys)
        ke.grid(row=0, column=1, sticky="ew", **pad)
        ke.bind("<FocusOut>", lambda e: self.normalize_keys())
        ttk.Button(f, text="Record...", command=self.record_keys).grid(row=0, column=2)
        self.v_keys.trace_add("write", lambda *a: self.on_action())
        self.wrapped_label(f, "Sent to whichever window has focus. For example win+ctrl+alt+1 or ctrl+shift+m. Media keys by name: "
                              + ", ".join(gm.MEDIA_KEY_NAMES) + ". Windows may not let the "
                              "recorder see every combo (Win+L, Ctrl+Alt+Del); type those.",
                           px=480, style="Muted.TLabel").grid(row=1, column=1, columnspan=2,
                                                               sticky="ew")
        self.action_frames["keys"] = f
        # open
        f = ttk.Frame(parent)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Open").grid(row=0, column=0, sticky="w", **pad)
        self.v_target = tk.StringVar()
        ttk.Entry(f, textvariable=self.v_target).grid(row=0, column=1, sticky="ew", **pad)
        bf = ttk.Frame(f)
        bf.grid(row=0, column=2)
        ttk.Button(bf, text="File...", command=self.browse_target_file).pack(side="left")
        ttk.Button(bf, text="Folder...", command=self.browse_target_dir).pack(
            side="left", padx=(self.px(4), 0))
        self.v_target.trace_add("write", lambda *a: self.on_action())
        self.wrapped_label(f, "A web address (https://...), a file or folder, or an app. "
                              "%VARIABLES% are expanded.", px=480,
                           style="Muted.TLabel").grid(row=1, column=1, columnspan=2, sticky="ew")
        self.action_frames["open"] = f
        # run
        f = ttk.Frame(parent)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Command").grid(row=0, column=0, sticky="nw", **pad)
        self.t_cmd = tk.Text(f, height=5, width=40, wrap="none", undo=True, font="TkDefaultFont")
        self.t_cmd.grid(row=0, column=1, sticky="ew", **pad)
        for ev in ("<KeyRelease>", "<<Paste>>", "<<Cut>>", "<<Undo>>", "<<Redo>>", "<FocusOut>"):
            self.t_cmd.bind(ev, lambda e: self.root.after_idle(self.on_action))
        ttk.Button(f, text="Program...", command=self.browse_program).grid(
            row=0, column=2, sticky="n")
        self.wrapped_label(f, "One argument per line: the first line is the program, each "
                              "further line one argument (no quoting needed). Runs without a "
                              "shell.", px=480, style="Muted.TLabel").grid(
            row=1, column=1, columnspan=2, sticky="ew")
        ttk.Label(f, text="Start in").grid(row=2, column=0, sticky="w", **pad)
        self.v_cwd = tk.StringVar()
        ttk.Entry(f, textvariable=self.v_cwd).grid(row=2, column=1, sticky="ew", **pad)
        ttk.Button(f, text="Folder...", command=self.browse_cwd).grid(row=2, column=2)
        self.v_cwd.trace_add("write", lambda *a: self.on_action())
        self.wrapped_label(f, "Optional working folder.", px=480,
                           style="Muted.TLabel").grid(row=3, column=1, sticky="w")
        self.action_frames["run"] = f

    # -- Effects tab
    def build_effects_tab(self, tab) -> None:
        tab.columnconfigure(0, weight=1)
        self.fx_target = self.wrapped_label(tab, "", px=520, style="Muted.TLabel")
        self.fx_target.grid(row=0, column=0, sticky="ew")
        cb = ttk.LabelFrame(tab, text="State colors", padding=self.px(8))
        cb.grid(row=1, column=0, sticky="ew", pady=(self.px(6), 0))
        cb.columnconfigure(1, weight=0)
        for i, st in enumerate(gm.COLOR_STATES):
            name, desc = STATE_TEXT[st]
            lf = ttk.Frame(cb)
            lf.grid(row=i, column=0, sticky="w", padx=(0, self.px(8)), pady=self.px(3))
            ttk.Label(lf, text=name, font=self.f_bold).pack(anchor="w")
            ttk.Label(lf, text=desc, style="Muted.TLabel", font=self.f_small).pack(anchor="w")
            ff = ttk.Frame(cb)
            ff.grid(row=i, column=1, sticky="w", pady=self.px(3))
            sw = tk.Label(ff, width=5, relief="sunken", bd=2)
            sw.pack(side="left", padx=(0, self.px(6)))
            var = tk.StringVar()
            ent = ttk.Entry(ff, textvariable=var, width=10)
            ent.pack(side="left")
            self.state_entries[st] = ent
            var.trace_add("write", lambda *a, s=st: self.on_state_color(s))
            ttk.Button(ff, text="Choose...",
                       command=lambda s=st: self.choose_state_color(s)).pack(
                side="left", padx=(self.px(6), 0))
            ttk.Button(ff, text="Preview on key",
                       command=lambda s=st: self.preview_state(s)).pack(
                side="left", padx=(self.px(6), 0))
            msg = ttk.Label(cb, text="", style="Err.TLabel")
            msg.grid(row=i, column=2, sticky="w", padx=(self.px(8), 0))
            self.state_vars[st], self.state_swatches[st], self.state_msgs[st] = var, sw, msg

        tb = ttk.LabelFrame(tab, text="Timing and effects", padding=self.px(8))
        tb.grid(row=2, column=0, sticky="ew", pady=(self.px(8), 0))
        tb.columnconfigure(3, weight=1)
        for i, s in enumerate(gm.SETTINGS):
            ttk.Label(tb, text=s.label).grid(row=2 * i, column=0, sticky="w",
                                             padx=(0, self.px(8)), pady=(self.px(3), 0))
            var = tk.StringVar()
            step = 1 if s.kind == "int" else (0.05 if s.hi <= 1 else 0.1 if s.hi <= 60 else 1)
            sp = ttk.Spinbox(tb, from_=s.lo, to=s.hi, increment=step, textvariable=var, width=8,
                             format="" if s.kind == "int" else "%.2f")
            sp.grid(row=2 * i, column=1, sticky="w", pady=(self.px(3), 0))
            self.setting_widgets[s.name] = sp
            ttk.Label(tb, text=s.unit, style="Muted.TLabel").grid(
                row=2 * i, column=2, sticky="w", padx=self.px(8), pady=(self.px(3), 0))
            msg = ttk.Label(tb, text="", style="Err.TLabel")
            msg.grid(row=2 * i, column=3, sticky="w")
            ttk.Label(tb, text=s.hint, style="Muted.TLabel", font=self.f_small).grid(
                row=2 * i + 1, column=0, columnspan=4, sticky="w")
            var.trace_add("write", lambda *a, n=s.name: self.on_setting(n))
            self.setting_vars[s.name], self.setting_msgs[s.name] = var, msg
        self.wrapped_label(tab, "Previews use the daemon's currently saved timing and the "
                                "colors shown above. After a preview the key returns to "
                                "normal by itself.", px=520, style="Muted.TLabel").grid(
            row=3, column=0, sticky="ew", pady=(self.px(8), 0))

    # -- bottom bar
    def build_status(self, root) -> None:
        bar = ttk.Frame(root, padding=(self.px(8), self.px(6)))
        bar.grid(row=2, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)
        self.dot = tk.Label(bar, text="●", fg="#888888", font=("Segoe UI", 14))
        self.dot._skip = True
        self.dot.grid(row=0, column=0, sticky="w")
        mid = ttk.Frame(bar)
        mid.grid(row=0, column=1, sticky="ew", padx=(self.px(4), self.px(8)))
        mid.columnconfigure(0, weight=1)
        self.daemon_lbl = ttk.Label(mid, text="")
        self.daemon_lbl.grid(row=0, column=0, sticky="w")
        self.msg_lbl = ttk.Label(mid, text="", style="Muted.TLabel", wraplength=self.px(560),
                                 justify="left")
        self.msg_lbl.grid(row=1, column=0, sticky="w")
        self.unsaved_lbl = ttk.Label(bar, text="", style="Warn.TLabel", font=self.f_bold)
        self.unsaved_lbl.grid(row=0, column=3, padx=self.px(8))
        self.v_dark = tk.BooleanVar(value=self.theme.dark)
        self.dark_chk = ttk.Checkbutton(bar, text="Dark mode", variable=self.v_dark,
                                        command=lambda: self.set_dark(self.v_dark.get()))
        self.dark_chk.grid(row=0, column=2, padx=self.px(8))
        self.revert_btn = ttk.Button(bar, text="Revert", command=self.revert)
        self.revert_btn.grid(row=0, column=4, padx=(0, self.px(6)))
        self.save_btn = ttk.Button(bar, text="Save  (Ctrl+S)", command=self.save)
        self.save_btn.grid(row=0, column=5)

    # ---- refreshing -----------------------------------------------------------

    def refresh_all(self) -> None:
        self.refresh_cells()
        self.load_key()
        self.load_effects()
        self.update_status()
        self.update_buttons()
        self.set_editable(self.doc is not None)
        self.draw_layout()
        self.load_tile_editor()

    def set_editable(self, on: bool) -> None:
        for page in (self.tab_key, self.tab_fx, self.row_btn):
            for w in ([page] + list(walk(page)) if page is not self.row_btn else [page]):
                if isinstance(w, (ttk.Frame, ttk.LabelFrame, ttk.Label, ttk.Separator)):
                    continue
                try:
                    if hasattr(w, "state"):
                        w.state(["!disabled"] if on else ["disabled"])
                    elif isinstance(w, tk.Text):
                        w.configure(state="normal" if on else "disabled")
                except tk.TclError:
                    pass
        if on:
            self.update_buttons()

    def refresh_cells(self) -> None:
        p = self.theme.p
        dup = self.doc.duplicate_triggers() if self.doc else {}
        for name, c in self.cells.items():
            s = self.doc.key_summary(name) if self.doc else {
                "label": "", "color": None, "trigger": "", "action": {"type": "none"},
                "apps": []}
            color = s["color"]
            if color:
                bg, fg = gm.color_hex(color), gm.text_color_for(color)
                tag = ""
            else:
                bg, fg = p["unset_bg"], p["unset_fg"]
                tag = "iCUE color"
            marks = ""
            if self.doc and self.doc.key_dirty(name):
                marks += " *"
            if name in dup:
                marks += " !"
                tag = "duplicate trigger"
            c["num"].configure(text=name + marks)
            c["tag"].configure(text=tag, font=self.f_bold if name in dup else self.f_ital)
            c["lab"].configure(text=trunc(s["label"], 20) if s["label"] else "(no label)")
            summ = gm.action_summary(s["action"])
            trig = s["trigger"]
            napps = len(s["apps"])
            if napps:
                summ = (summ + " " if summ else "") + f"(+{napps} app{'s' if napps > 1 else ''})"
            c["info"].configure(text=trunc(trig, 24) + "\n" + trunc(summ, 28))
            for w in (c["body"], c["top"], c["num"], c["tag"], c["lab"], c["info"]):
                w.configure(bg=bg)
            for w in (c["num"], c["tag"], c["lab"], c["info"]):
                w.configure(fg=fg)
            sel = name == self.selected
            pad = self.px(3) if sel else self.px(1)
            c["body"].pack_configure(padx=pad, pady=pad)
            c["frame"].configure(background=p["accent"] if sel else p["ring"],
                                 highlightbackground=p["bg"], highlightcolor=p["focus"],
                                 takefocus=1 if sel else 0)

    def update_title(self) -> None:
        d = bool(self.doc and self.doc.dirty)
        self.root.title(f"G-key editor - {os.path.basename(self.config_path)}"
                        + (" *" if d else ""))

    def update_status(self) -> None:
        p = self.theme.p
        colors = {"ok": p["dot_ok"], "warn": p["dot_warn"], "down": p["dot_down"]}
        self.dot.configure(fg=colors[self.daemon_level], bg=p["bg"])
        self.daemon_lbl.configure(text=self.daemon_text)
        d = bool(self.doc and self.doc.dirty)
        self.unsaved_lbl.configure(text="● Unsaved changes" if d else "")
        if self.load_error:
            self.msg_lbl.configure(text="Config not loaded: " + self.load_error.splitlines()[0],
                                   style="Err.TLabel")
        self.update_title()

    def set_message(self, text: str, level: str = "muted") -> None:
        self.msg_lbl.configure(text=text, style={"muted": "Muted.TLabel", "err": "Err.TLabel",
                                                 "warn": "Warn.TLabel", "ok": "Ok.TLabel"}[level])

    def update_buttons(self) -> None:
        doc = self.doc
        dirty = bool(doc and doc.dirty)
        up = self.daemon_level != "down"
        self.save_btn.state(["!disabled"] if dirty else ["disabled"])
        self.revert_btn.state(["!disabled"] if (dirty or doc is None) else ["disabled"])
        self.revert_btn.configure(text="Revert" if doc else "Retry loading")
        has_action = bool(doc) and doc.get_action(self.selected, self.sel_app)["type"] != "none"
        self.app_remove_btn.state(["!disabled"] if (doc and self.sel_app) else ["disabled"])
        can_test = bool(doc) and not dirty and up and has_action
        self.test_btn.state(["!disabled"] if can_test else ["disabled"])
        if not doc:
            note = ""
        elif dirty:
            note = "Save first: Test runs the saved action."
        elif not has_action:
            note = "Nothing to test here: no action is set."
        elif not up:
            note = "The daemon isn't running."
        else:
            note = ""
        self.test_note = note
        if note and not self.test_msg_is_result:
            self.test_msg.configure(text=note, style="Muted.TLabel")
        elif not note and not self.test_msg_is_result:
            self.test_msg.configure(text="")
        can_tidy = bool(doc) and not dirty and up
        self.tidy_note = ("" if can_tidy else "Save your changes first." if dirty
                          else "The daemon isn't running." if doc else "")
        for b in (self.preview_tidy_btn, self.tidy_btn):
            b.state(["!disabled"] if can_tidy else ["disabled"])
        if hasattr(self, "tile_clear_btn"):
            self.update_layout_controls()
        has_color = bool(doc) and doc.key_color(self.selected) is not None
        self.preview_btn.state(["!disabled"] if (up and has_color) else ["disabled"])
        self.row_btn.state(["!disabled"] if doc else ["disabled"])
        self.update_title()

    test_msg_is_result = False

    def after_edit(self) -> None:
        self.draw_layout()
        self.refresh_cells()
        self.update_problems()
        self.test_msg_is_result = False
        self.update_buttons()
        self.update_status()

    def update_problems(self) -> None:
        if not self.doc:
            return
        name = self.selected
        probs = [p for p in self.doc.validate() if p.startswith(name + ":")
                 and "already used by" not in p]
        probs += [m for m in self.invalid.values()]
        dup = self.doc.duplicate_triggers().get(name)
        bad_trigger = bool(dup) or any(q.startswith(f"{name}: trigger") for q in
                                       self.doc.validate())
        self.trigger_entry.state(["invalid"] if bad_trigger else ["!invalid"])
        slot_problems = [q for q in self.doc.validate() if q.startswith("arrange.slots")]
        if hasattr(self, "layout_problem"):
            self.layout_problem.configure(text=("Fix before saving:\n- " + "\n- ".join(
                slot_problems)) if slot_problems else "")
        self.problem_lbl.configure(
            text=("Fix before saving:\n- " + "\n- ".join(probs)) if probs else "")
        trig = (self.doc.get_key(name).get("trigger") or "").strip()
        has_action = self.doc.has_any_action(name)
        if dup:
            self.trigger_note.configure(
                text=f"Same trigger as {', '.join(dup)}. Each key needs its own combination.",
                style="Err.TLabel")
        elif trig and not has_action:
            self.trigger_note.configure(
                text="Needs an action: the daemon only listens for the shortcut on keys that "
                     "have one.", style="Muted.TLabel")
        else:
            self.trigger_note.configure(text="", style="Muted.TLabel")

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
        self.load_key()
        self.update_buttons()
        if focus and not self.smoke:
            self.cells[name]["frame"].focus_set()

    def load_key(self) -> None:
        name = self.selected
        r, c = gm.key_row(name) + 1, gm.key_col(name) + 1
        self.key_title.configure(text=f"{name}   (row {r}, column {c})")
        first, last = gm.row_keys(name)[0], gm.row_keys(name)[-1]
        self.row_btn.configure(text=f"Apply {name}'s color to {first}-{last}")
        self.row_note.configure(text=f"Copies this key's resting color (or 'iCUE color') onto "
                                     f"the other keys in row {r}. Undo with Revert.")
        self.fx_target.configure(text=f"Previews light up {name}. Changes apply to all keys.")
        if not self.doc:
            return
        e = self.doc.get_key(name)
        s = self.doc.key_summary(name)
        self.loading = True
        try:
            self.v_label.set(e.get("label") or "")
            self.v_hex.set(gm.color_hex(s["color"]) if s["color"] else "")
            self.v_trigger.set(e.get("trigger") or "")
            self.fill_apps()
            self.fill_action()
            self.hex_entry.state(["!invalid"])
            self.update_swatch()
        finally:
            self.loading = False
        self.update_problems()

    def fill_apps(self) -> None:
        """Refresh the app selector (call with self.loading set)."""
        apps = self.doc.get_apps(self.selected)
        if self.sel_app not in apps:
            self.sel_app = None
        self.app_box.configure(values=[APP_DEFAULT] + list(apps))
        self.v_app.set(self.sel_app or APP_DEFAULT)

    def fill_action(self) -> None:
        """Load the action widgets from the selected scope (call with self.loading set)."""
        a = self.doc.get_action(self.selected, self.sel_app)
        t = a["type"] if a["type"] in gm.ACTION_LABELS else "none"
        self.v_type.set(gm.ACTION_LABELS[t])
        self.v_keys.set(a.get("keys") or "" if isinstance(a.get("keys"), str) else "")
        self.v_target.set(a.get("target") or "" if isinstance(a.get("target"), str) else "")
        cmd = a.get("command")
        self.t_cmd.delete("1.0", "end")
        if isinstance(cmd, list):
            self.t_cmd.insert("1.0", "\n".join(str(x) for x in cmd))
        self.t_cmd.edit_reset()
        self.v_cwd.set(a.get("cwd") or "" if isinstance(a.get("cwd"), str) else "")
        self.show_action_frame(t)

    def on_app_selected(self) -> None:
        shown = self.v_app.get()
        self.sel_app = None if shown == APP_DEFAULT else shown
        self.loading = True
        try:
            self.fill_action()
        finally:
            self.loading = False
        self.test_msg_is_result = False
        self.update_buttons()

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
        self.loading = True
        try:
            self.fill_apps()
            self.fill_action()
        finally:
            self.loading = False
        self.after_edit()

    def remove_app(self) -> None:
        if not self.doc or not self.sel_app:
            return
        if not self.dlg.yesno("Remove app", f"Remove {self.sel_app} from {self.selected}? "
                                   "Its action is deleted."):
            return
        self.doc.remove_app(self.selected, self.sel_app)
        self.sel_app = None
        self.loading = True
        try:
            self.fill_apps()
            self.fill_action()
        finally:
            self.loading = False
        self.after_edit()

    def update_swatch(self) -> None:
        p = self.theme.p
        color = self.doc.key_color(self.selected) if self.doc else None
        self.swatch._skip = True
        if color:
            self.swatch.configure(bg=gm.color_hex(color), fg=gm.text_color_for(color), text="")
            self.color_note.configure(text="")
        else:
            self.swatch.configure(bg=p["unset_bg"], text="iCUE", fg=p["unset_fg"],
                                  font=self.f_small)
            self.color_note.configure(
                text="No color set: the key shows the iCUE profile's color.",
                style="Muted.TLabel")
        if self.invalid.get("key.color"):
            self.color_note.configure(text=self.invalid["key.color"], style="Err.TLabel")

    def show_action_frame(self, t: str) -> None:
        for k, f in self.action_frames.items():
            if k == t:
                f.grid(row=0, column=0, sticky="ew")
            else:
                f.grid_remove()

    def current_type(self) -> str:
        shown = self.v_type.get()
        for t, label in gm.ACTION_LABELS.items():
            if label == shown:
                return t
        return "none"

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
        self.edit(label=self.v_label.get())

    def on_hex(self) -> None:
        if self.loading or not self.doc:
            return
        try:
            color = gm.parse_color(self.v_hex.get())
        except ValueError as e:
            self.invalid["key.color"] = f"Color: {e}"
            self.hex_entry.state(["invalid"])
            self.update_swatch()
            self.after_edit()
            return
        self.invalid.pop("key.color", None)
        self.hex_entry.state(["!invalid"])
        self.edit(color=color)
        self.update_swatch()

    def choose_key_color(self) -> None:
        cur = self.doc.key_color(self.selected) if self.doc else None
        hexv = self.dlg.askcolor(gm.color_hex(cur) if cur else "#0078ff",
                                 f"{self.selected} resting color")
        if hexv:
            self.v_hex.set(hexv)

    def on_trigger(self) -> None:
        self.edit(trigger=self.v_trigger.get())

    def normalize_trigger(self) -> None:
        if self.loading or self.v_trigger.get() == getattr(self, "_trig_in", None):
            return
        try:
            n = gm.normalize_combo(self.v_trigger.get())
        except ValueError:
            return
        if n != self.v_trigger.get():
            self.v_trigger.set(n)

    def normalize_keys(self) -> None:
        try:
            n = gm.normalize_combo(self.v_keys.get())
        except ValueError:
            return
        if n != self.v_keys.get():
            self.v_keys.set(n)

    def on_type_selected(self) -> None:
        self.show_action_frame(self.current_type())
        self.on_action()

    def on_action(self) -> None:
        if self.loading or not self.doc:
            return
        t = self.current_type()
        a: dict = {"type": t}
        if t == "keys":
            a["keys"] = self.v_keys.get().strip()
        elif t == "open":
            a["target"] = self.v_target.get().strip()
        elif t == "run":
            lines = [ln.rstrip("\r") for ln in self.t_cmd.get("1.0", "end-1c").split("\n")]
            a["command"] = [ln for ln in lines if ln.strip()]
            a["cwd"] = self.v_cwd.get().strip()
        try:
            self.doc.set_action(self.selected, self.sel_app, a)
        except (gm.ConfigError, KeyError) as e:
            self.dlg.error("Can't edit", str(e))
            return
        self.after_edit()

    # recording
    def record_trigger(self) -> None:
        c = self.dlg.record("Record trigger")
        if c:
            self.v_trigger.set(c)

    def record_keys(self) -> None:
        c = self.dlg.record("Record keys to send")
        if c:
            self.v_keys.set(c)

    # browsing
    @staticmethod
    def _norm(p: str) -> str:
        return os.path.normpath(p) if p else p

    def browse_target_file(self) -> None:
        p = self.dlg.openfile("File or app to open")
        if p:
            self.v_target.set(self._norm(p))

    def browse_target_dir(self) -> None:
        p = self.dlg.opendir("Folder to open")
        if p:
            self.v_target.set(self._norm(p))

    def browse_program(self) -> None:
        p = self.dlg.openfile("Program to run", [
            ("Programs", "*.exe *.bat *.cmd *.com *.ps1"), ("All files", "*.*")])
        if not p:
            return
        lines = self.t_cmd.get("1.0", "end-1c").split("\n")
        lines[0] = self._norm(p)
        self.t_cmd.delete("1.0", "end")
        self.t_cmd.insert("1.0", "\n".join(lines))
        self.on_action()

    def browse_cwd(self) -> None:
        p = self.dlg.opendir("Start in folder")
        if p:
            self.v_cwd.set(self._norm(p))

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

    def test_macro(self) -> None:
        name, app = self.selected, self.sel_app
        a = self.doc.get_action(name, app) if self.doc else {}
        where = f"{name} in {app}" if app else name
        self.test_msg_is_result = True
        self.test_msg.configure(text=f"Running {where}...", style="Muted.TLabel")

        def done(r: gm.Reply):
            if r.ok:
                extra = (" Keys go to whichever window has focus." if a.get("type") == "keys"
                         else "")
                self.test_msg.configure(text=f"{where}: action started.{extra}",
                                        style="Ok.TLabel")
            else:
                self.test_msg.configure(text=f"{name}: {r.error}", style="Err.TLabel")

        self.bg(lambda: self.client.macro(name, app), done)

    def end_preview(self) -> None:
        if self.preview_timer:
            self.root.after_cancel(self.preview_timer)
            self.preview_timer = None
        key, self.preview_key = self.preview_key, None
        if key:
            self.bg(lambda: self.client.led(key, "idle"))

    def start_preview(self, state: str, color) -> None:
        name = self.selected
        if self.preview_key and self.preview_key != name:
            self.end_preview()
        if self.preview_timer:
            self.root.after_cancel(self.preview_timer)
        self.preview_key = name

        def done(r: gm.Reply):
            if not r.ok:
                self.set_message(f"Preview failed: {r.error}", "err")
                self.preview_key = None

        self.bg(lambda: self.client.led(name, state, color), done)
        self.preview_timer = self.root.after(PREVIEW_MS, self.end_preview)
        self.set_message(f"Previewing {state} on {name}...")

    def preview_key_color(self) -> None:
        color = self.doc.key_color(self.selected) if self.doc else None
        if color:
            self.start_preview("active", color)

    def preview_state(self, state: str) -> None:
        if self.daemon_level == "down":
            self.set_message("Preview needs the daemon to be running.", "warn")
            return
        self.start_preview(state, self.doc.get_state_color(state) if self.doc else None)

    # -- Window layout tab
    def build_layout_tab(self, tab) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        self.wrapped_label(
            tab, "Give a FancyZones tile a priority program: when you tidy, that program's "
                 "windows always go to its tile, even if they are visible somewhere else. "
                 "Click a tile (or use the arrow keys and Tab), then choose the program.",
            px=560, style="Muted.TLabel").grid(row=0, column=0, sticky="ew")
        self.cv = tk.Canvas(tab, height=self.px(250), width=self.px(520), bd=0,
                            highlightthickness=2, takefocus=1)
        self.cv._skip = True
        self.cv.grid(row=1, column=0, sticky="nsew", pady=(self.px(6), self.px(6)))
        self.cv.bind("<Configure>", lambda e: self.draw_layout())
        self.cv.bind("<Button-1>", self.on_cv_click)
        self.cv.bind("<Motion>", self.on_cv_motion)
        self.cv.bind("<Leave>", lambda e: self.cv_hover_end())
        self.cv.bind("<FocusIn>", self.on_cv_focus)
        self.cv.bind("<FocusOut>", lambda e: self.draw_layout())
        for keysym, d in (("Left", "left"), ("Right", "right"), ("Up", "up"), ("Down", "down")):
            self.cv.bind(f"<{keysym}>", lambda e, d=d: self.move_tile(d))
        self.cv.bind("<Tab>", lambda e: self.step_tile(1))
        self.cv.bind("<Shift-Tab>", lambda e: self.step_tile(-1))
        self.cv_tip = Tooltip(self.theme, self.cv, None)
        self._hover_key = None
        self._hover_job = None
        self._draw_job = None

        box = ttk.LabelFrame(tab, text="Selected tile", padding=self.px(8))
        box.grid(row=2, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)
        self.tile_info = self.wrapped_label(box, "No tile selected.", px=540)
        self.tile_info.grid(row=0, column=0, columnspan=4, sticky="ew")
        ttk.Label(box, text="Priority program").grid(row=1, column=0, sticky="w",
                                                      padx=(0, self.px(8)), pady=self.px(4))
        self.v_prog = tk.StringVar(value=gm.ANY_PROGRAM)
        self.prog_box = ttk.Combobox(box, textvariable=self.v_prog, values=[gm.ANY_PROGRAM])
        self.prog_box.grid(row=1, column=1, sticky="ew", pady=self.px(4))
        for ev in ("<<ComboboxSelected>>", "<Return>", "<FocusOut>"):
            self.prog_box.bind(ev, lambda e: self.apply_program())
        self.prog_browse = ttk.Button(box, text="Browse...", command=self.browse_slot_program)
        self.prog_browse.grid(row=1, column=2, padx=(self.px(6), 0))
        self.tile_clear_btn = ttk.Button(box, text="Clear tile", command=self.clear_tile)
        self.tile_clear_btn.grid(row=1, column=3, padx=(self.px(4), 0))
        self.mon_clear_btn = ttk.Button(box, text="Clear monitor", command=self.clear_monitor)
        self.mon_clear_btn.grid(row=1, column=4, padx=(self.px(4), 0))
        self.tile_usage = self.wrapped_label(box, "", px=540, style="Muted.TLabel")
        self.tile_usage.grid(row=2, column=0, columnspan=5, sticky="ew")

        bar = ttk.Frame(tab)
        bar.grid(row=3, column=0, sticky="ew", pady=(self.px(8), 0))
        self.refresh_btn = ttk.Button(bar, text="Refresh", command=self.refresh_snapshot)
        self.refresh_btn.pack(side="left")
        self.preview_tidy_btn = ttk.Button(bar, text="Preview tidy",
                                           command=lambda: self.tidy(True))
        self.preview_tidy_btn.pack(side="left", padx=(self.px(8), 0))
        self.tidy_btn = ttk.Button(bar, text="Tidy now", command=lambda: self.tidy(False))
        self.tidy_btn.pack(side="left", padx=(self.px(8), 0))
        self.layout_msg = self.wrapped_label(tab, "", px=560, style="Muted.TLabel")
        self.layout_msg.grid(row=4, column=0, sticky="ew", pady=(self.px(4), 0))
        self.layout_problem = self.wrapped_label(tab, "", px=560, style="Err.TLabel")
        self.layout_problem.grid(row=6, column=0, sticky="ew")
        rf = ttk.Frame(tab)
        rf.grid(row=5, column=0, sticky="ew")
        rf.columnconfigure(0, weight=1)
        self.t_result = tk.Text(rf, height=5, wrap="word", state="disabled")
        self.t_result.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(rf, orient="vertical", command=self.t_result.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.t_result.configure(yscrollcommand=sb.set)

    # snapshot (FancyZones layouts + running programs), read off the Tk thread
    def refresh_snapshot(self) -> None:
        if self.snap_loading or self.closing:
            return
        self.snap_loading = True
        self.layout_msg.configure(text="Reading FancyZones layouts and running programs...",
                                  style="Muted.TLabel")
        arrange = self.doc.data.get("arrange") if self.doc else None
        cfg = copy.deepcopy(arrange) if isinstance(arrange, dict) else {}
        provider = self.snapshot_provider
        self.bg(lambda: gm.fetch_snapshot(provider, cfg), self.on_snapshot)

    def on_snapshot(self, r: gm.Reply) -> None:
        self.snap_loading = False
        self.apply_program()
        if r.ok:
            self.snapshot, self.snap_error = r.data, ""
            self.layout_msg.configure(text="", style="Muted.TLabel")
        else:
            self.snap_error = r.error
            self.layout_msg.configure(
                text="Can't read the FancyZones layouts: " + r.error
                     + ("" if not self.snapshot else " (showing the previous reading)"),
                style="Err.TLabel")
        if self.sel_tile is None or self.sel_tile not in self.tile_meta_for_snapshot():
            self.sel_tile = next(iter(self.editable_keys()), None)
        self.draw_layout()
        self.load_tile_editor()
        self.update_buttons()

    def tile_meta_for_snapshot(self) -> dict:
        out = {}
        for mon in (self.snapshot.monitors if self.snapshot else []):
            for i in range(len(mon["zones"])):
                out[(mon["name"], i)] = mon
        return out

    def editable_keys(self) -> list:
        return [k for k, mon in self.tile_meta_for_snapshot().items()
                if gm.monitor_editable(mon)]

    def tile_order(self) -> list:
        return list(self.tile_meta_for_snapshot())

    # drawing
    def schedule_draw(self) -> None:
        if self._draw_job is None:
            self._draw_job = self.root.after_idle(self._do_draw)

    def _do_draw(self) -> None:
        self._draw_job = None
        self.draw_layout()

    def draw_layout(self) -> None:
        if not hasattr(self, "cv") or self.closing:
            return
        cv, p = self.cv, self.theme.p
        cv.delete("all")
        cv.configure(background=p["bg"], highlightbackground=p["bg"], highlightcolor=p["accent"])
        W = max(cv.winfo_width(), 50)
        H = max(cv.winfo_height(), 50)
        if W <= 60 and cv.winfo_reqwidth() > W:
            W, H = cv.winfo_reqwidth(), cv.winfo_reqheight()
        self.tiles, self.tile_meta = [], {}
        mons = self.snapshot.monitors if self.snapshot else []
        if not mons:
            msg = ("Can't read the layouts." if self.snap_error else
                   "Reading layouts..." if self.snap_loading else "No monitors found.")
            cv.create_text(W / 2, H / 2, text=msg, fill=p["muted"], font=self.f_cell)
            return
        pad = self.px(12)
        tf = gm.fit_transform([m["rect"] for m in mons], W, H, pad)
        cw = max(self.f_small.measure("0"), 1)
        lh = self.f_small.metrics("linespace")
        hdr = lh + self.px(4)
        focused = self.root.focus_get() is cv
        sel_rect = None
        for mon in mons:
            x1, y1, x2, y2 = gm.to_canvas(mon["rect"], tf)
            ignored = mon["ignored"] or not mon["managed"]
            editable = gm.monitor_editable(mon)
            cv.create_rectangle(x1, y1, x2, y2, fill=p["bg"] if ignored else p["tab"],
                                outline=p["border"], width=2, dash=(4, 3) if ignored else ())
            assign = self.doc.get_slots(mon["name"], mon["layout_id"]) if (
                self.doc and mon["layout_id"]) else {}
            for i, z in enumerate(mon["zones"]):
                tx1, ty1, tx2, ty2 = gm.to_canvas(z, tf)
                tx1, ty1, tx2, ty2 = tx1 + 1, ty1 + 1, tx2 - 1, ty2 - 1
                if tx2 < tx1 or ty2 < ty1:
                    tx2, ty2 = max(tx1, tx2), max(ty1, ty2)
                prog = assign.get(i)
                if ignored:
                    fill, fg = p["field_disabled"], p["disabled"]
                elif prog:
                    fill, fg = p["select_bg"], p["select_fg"]
                else:
                    fill, fg = p["field"], p["fg"]
                cv.create_rectangle(tx1, ty1, tx2, ty2, fill=fill, outline=p["border"], width=1,
                                    dash=(3, 3) if ignored else ())
                key = (mon["name"], i)
                self.tiles.append((key, (tx1, ty1, tx2, ty2)))
                self.tile_meta[key] = {"mon": mon, "idx": i, "program": prog,
                                       "editable": editable, "zone": z,
                                       "rect": (tx1, ty1, tx2, ty2)}
                self._tile_text(cv, (tx1, ty1, tx2, ty2), i + 1, prog, fg, cw, lh)
                if key == self.sel_tile:
                    sel_rect = (tx1, ty1, tx2, ty2)
            # monitor header band over the top edge
            title = f"{mon['name']} - {mon['title']}" if mon["title"] != mon["name"] else mon["name"]
            if mon["layout"]:
                title += f" - {mon['layout']}"
            if ignored:
                title += " - Ignored" if mon["ignored"] else " - Not managed"
            n = int((x2 - x1 - 8) / cw)
            if n >= 3 and y2 - y1 > hdr * 2:
                cv.create_rectangle(x1, y1, x2, y1 + hdr, fill=p["bg"] if ignored else p["tab"],
                                    outline="")
                cv.create_text(x1 + 4, y1 + hdr / 2, anchor="w", text=gm.fit_text(title, n),
                               fill=p["disabled"] if ignored else p["tab_fg"], font=self.f_small)
            if not mon["zones"]:
                cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=gm.fit_text(
                    "No tiles (no FancyZones layout)", max(int((x2 - x1 - 8) / cw), 1)),
                    fill=p["disabled"] if ignored else p["muted"], font=self.f_small)
        if sel_rect:
            x1, y1, x2, y2 = sel_rect
            cv.create_rectangle(x1, y1, x2, y2, outline=p["accent"], width=3)
            if focused:
                cv.create_rectangle(x1 + 4, y1 + 4, x2 - 4, y2 - 4, outline=p["focus"],
                                    dash=(2, 2))

    def _tile_text(self, cv, rect, number, prog, fg, cw, lh) -> None:
        x1, y1, x2, y2 = rect
        w, h = x2 - x1, y2 - y1
        label = prog or "Any"
        chars = int((w - 6) / cw)
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if chars < 1 or h < lh:
            return
        if h >= 2 * lh + 4 and chars >= 1:
            cv.create_text(cx, cy - lh / 2, text=str(number), fill=fg, font=self.f_bold)
            cv.create_text(cx, cy + lh / 2, text=gm.fit_text(label, chars), fill=fg,
                           font=self.f_small)
        else:
            cv.create_text(cx, cy, text=gm.fit_text(f"{number} {label}", chars) or str(number)[:1],
                           fill=fg, font=self.f_small)

    # selection
    def select_tile(self, key) -> None:
        self.apply_program()  # a typed name belongs to the tile it was typed for
        if key is None or key == self.sel_tile:
            return
        self.sel_tile = key
        self.draw_layout()
        self.load_tile_editor()

    def on_cv_click(self, e) -> None:
        if not self.smoke:
            self.cv.focus_set()
        key = gm.hit_tile(self.tiles, e.x, e.y)
        if key:
            self.select_tile(key)

    def on_cv_focus(self, e=None) -> None:
        if self.sel_tile is None and self.tiles:
            self.sel_tile = self.tiles[0][0]
            self.load_tile_editor()
        self.draw_layout()

    def move_tile(self, direction: str) -> str:
        key = gm.neighbor_tile(self.tiles, self.sel_tile, direction)
        if key is not None:
            self.select_tile(key)
        return "break"

    def step_tile(self, step: int):
        order = [k for k, _ in self.tiles]
        if self.sel_tile not in order:
            return None
        i = order.index(self.sel_tile) + step
        if 0 <= i < len(order):
            self.select_tile(order[i])
            return "break"
        return None  # past the ends: let Tab move on to the next control

    def on_cv_motion(self, e) -> None:
        key = gm.hit_tile(self.tiles, e.x, e.y)
        if key == self._hover_key:
            return
        self.cv_hover_end()
        self._hover_key = key
        if key:
            self._hover_job = self.cv.after(450, lambda: self._hover_show(key, e.x_root, e.y_root))

    def _hover_show(self, key, x, y) -> None:
        meta = self.tile_meta.get(key)
        if meta and self._hover_key == key:
            z = meta["zone"]
            text = (f"{meta['mon']['name']}, tile {meta['idx'] + 1}\n"
                    f"Program: {meta['program'] or gm.ANY_PROGRAM}\n"
                    f"{int(z[2] - z[0])} x {int(z[3] - z[1])} px")
            if not meta["editable"]:
                text += "\nIgnored: not editable"
            self.cv_tip.show_text(x + 12, y + 16, text)

    def cv_hover_end(self) -> None:
        if self._hover_job:
            try:
                self.cv.after_cancel(self._hover_job)
            except tk.TclError:
                pass
            self._hover_job = None
        self._hover_key = None
        self.cv_tip.hide()

    def sel_meta(self):
        return self.tile_meta.get(self.sel_tile) if self.sel_tile else None

    def program_choices(self, current=None) -> list[str]:
        progs = gm.merge_programs(self.snapshot.programs if self.snapshot else [],
                                  self.doc.configured_programs() if self.doc else [], current)
        return [gm.ANY_PROGRAM] + progs

    def load_tile_editor(self) -> None:
        meta = self.sel_meta()
        self.loading = True
        try:
            if not meta:
                self.tile_info.configure(text="No tile selected.")
                self.v_prog.set(gm.ANY_PROGRAM)
                self.prog_box.configure(values=self.program_choices())
                self.tile_usage.configure(text="")
            else:
                mon = meta["mon"]
                prog = meta["program"]
                self.prog_box.configure(values=self.program_choices(prog))
                self.v_prog.set(prog or gm.ANY_PROGRAM)
                z = meta["zone"]
                self.tile_info.configure(
                    text=f"{mon['name']} ({mon['title']}), tile {meta['idx'] + 1} of "
                         f"{len(mon['zones'])}, layout '{mon['layout']}', "
                         f"{int(z[2] - z[0])} x {int(z[3] - z[1])} px"
                         + ("" if meta["editable"] else
                            ". This monitor is ignored or not managed by FancyZones, so its "
                            "tiles can't be edited."))
                assign = self.doc.get_slots(mon["name"], mon["layout_id"]) if self.doc else {}
                multi = gm.program_usage(assign)
                lines = [f"{p} has {len(t)} tiles ({', '.join(map(str, t))}): its first window "
                         f"goes to tile {t[0]}, the next to tile {t[1]}"
                         + (", and so on." if len(t) > 2 else ".") for p, t in multi.items()]
                lines.append("With several tiles for one program, its Nth window goes to its "
                             "Nth tile (in tile-number order).")
                self.tile_usage.configure(text="\n".join(lines))
        finally:
            self.loading = False
        self.update_layout_controls()

    def update_layout_controls(self) -> None:
        meta = self.sel_meta()
        ok = bool(self.doc) and bool(meta) and meta["editable"]
        for w in (self.prog_box, self.prog_browse, self.tile_clear_btn):
            w.state(["!disabled"] if ok else ["disabled"])
        self.tile_clear_btn.state(["!disabled"] if ok and meta["program"] else ["disabled"])
        has_any = ok and bool(self.doc.get_slots(meta["mon"]["name"], meta["mon"]["layout_id"]))
        self.mon_clear_btn.state(["!disabled"] if has_any else ["disabled"])
        self.refresh_btn.state(["disabled"] if self.snap_loading else ["!disabled"])

    # editing
    def apply_program(self) -> None:
        meta = self.sel_meta()
        if self.loading or not self.doc or not meta or not meta["editable"]:
            return
        mon = meta["mon"]
        try:
            changed = self.doc.set_slot(mon["name"], mon["layout_id"], meta["idx"],
                                        self.v_prog.get())
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
            return
        if changed:
            self.after_edit()
            self.load_tile_editor()

    def browse_slot_program(self) -> None:
        p = self.dlg.openfile("Choose a program", [("Programs", "*.exe"), ("All files", "*.*")])
        name = gm.normalize_program(p)
        if name:
            self.v_prog.set(name)
            self.apply_program()

    def clear_tile(self) -> None:
        self.v_prog.set(gm.ANY_PROGRAM)
        self.apply_program()

    def clear_monitor(self) -> None:
        meta = self.sel_meta()
        if not self.doc or not meta or not meta["editable"]:
            return
        mon = meta["mon"]
        n = len(self.doc.get_slots(mon["name"], mon["layout_id"]))
        if n and not self.dlg.yesno("Clear monitor", f"Clear all {n} tile assignment(s) of "
                                    f"{mon['name']} for layout '{mon['layout']}'? Other layouts "
                                    "keep theirs."):
            return
        self.doc.clear_layout_slots(mon["name"], mon["layout_id"])
        self.after_edit()
        self.load_tile_editor()

    # tidy via the daemon
    def set_result(self, lines: list[str]) -> None:
        self.t_result.configure(state="normal")
        self.t_result.delete("1.0", "end")
        self.t_result.insert("1.0", "\n".join(lines))
        self.t_result.configure(state="disabled")

    def tidy(self, dry_run: bool) -> None:
        self.apply_program()
        if not self.doc or self.doc.dirty or self.daemon_level == "down":
            return
        if not dry_run and not self.dlg.yesno(
                "Tidy now", "This moves windows on your desktop right now. Continue?"):
            return
        self.set_result(["Working..."])
        self.bg(lambda: self.client.arrange(dry_run), lambda r: self.on_tidy(r, dry_run))

    def on_tidy(self, r: gm.Reply, dry_run: bool) -> None:
        if not r.ok:
            self.set_result([f"Failed: {r.error}"])
            return
        d = r.data if isinstance(r.data, dict) else {}
        acts = [str(a) for a in d.get("actions") or []]
        head = (f"{'Would move' if dry_run else 'Moved'} {d.get('moves', len(acts))} of "
                f"{d.get('windows', '?')} windows ({d.get('overlapping', 0)} overlapping).")
        self.set_result([head] + (["  " + a for a in acts] if acts else ["Nothing to move."]))

    # ---- effects --------------------------------------------------------------

    def load_effects(self) -> None:
        if not self.doc:
            return
        self.loading = True
        try:
            self.invalid = {k: v for k, v in self.invalid.items() if not k.startswith("fx.")}
            for st in gm.COLOR_STATES:
                c = self.doc.get_state_color(st)
                self.state_vars[st].set(gm.color_hex(c))
                self.state_swatches[st].configure(bg=gm.color_hex(c))
                self.state_msgs[st].configure(text="")
                self.state_entries[st].state(["!invalid"])
            for s in gm.SETTINGS:
                v = self.doc.get_setting(s.name)
                self.setting_vars[s.name].set(str(v))
                self.setting_msgs[s.name].configure(text="")
                self.setting_widgets[s.name].state(["!invalid"])
        finally:
            self.loading = False

    def on_state_color(self, st: str) -> None:
        if self.loading or not self.doc:
            return
        key = f"fx.color.{st}"
        try:
            c = gm.parse_color(self.state_vars[st].get())
            if c is None:
                raise ValueError("a color is required here")
        except ValueError as e:
            self.invalid[key] = f"{STATE_TEXT[st][0]} color: {e}"
            self.state_msgs[st].configure(text=str(e))
            self.state_entries[st].state(["invalid"])
            self.after_edit()
            return
        self.invalid.pop(key, None)
        self.state_entries[st].state(["!invalid"])
        self.state_msgs[st].configure(text="")
        self.state_swatches[st].configure(bg=gm.color_hex(c))
        try:
            self.doc.set_state_color(st, c)
        except gm.ConfigError as e:
            self.dlg.error("Can't edit", str(e))
        self.after_edit()

    def choose_state_color(self, st: str) -> None:
        cur = self.doc.get_state_color(st) if self.doc else [0, 120, 255]
        hexv = self.dlg.askcolor(gm.color_hex(cur), f"{STATE_TEXT[st][0]} color")
        if hexv:
            self.state_vars[st].set(hexv)

    def on_setting(self, name: str) -> None:
        if self.loading or not self.doc:
            return
        s = gm.SETTINGS_BY_NAME[name]
        key = f"fx.{name}"
        try:
            v = gm.parse_number(self.setting_vars[name].get(), s)
        except ValueError as e:
            self.invalid[key] = f"{s.label}: {e}"
            self.setting_msgs[name].configure(text=str(e))
            self.setting_widgets[name].state(["invalid"])
            self.after_edit()
            return
        self.invalid.pop(key, None)
        self.setting_msgs[name].configure(text="")
        self.setting_widgets[name].state(["!invalid"])
        self.doc.set_setting(name, v)
        self.after_edit()

    # ---- save / revert / close ------------------------------------------------

    def save(self) -> bool:
        """Returns True if the file was written."""
        doc = self.doc
        if doc is None:
            return False
        self.apply_program()  # Ctrl+S doesn't move focus out of the program box
        if self.invalid:
            self.dlg.error("Not saved", "Fix these first:\n- " + "\n- ".join(
                self.invalid.values()))
            return False
        if not doc.dirty:
            self.set_message("Nothing to save.")
            return False
        try:
            try:
                doc.save()
            except gm.ConflictError:
                choice = self.dlg.choice(
                    "Config changed on disk",
                    "config.json was changed by something else since you opened it.\n\n"
                    "Overwrite replaces it with your version (the other version is kept as "
                    "config.json.bak). Reload throws away your edits and loads the file as "
                    "it is now.",
                    [("Overwrite", "overwrite"), ("Reload", "reload"), ("Cancel", "cancel")],
                    "cancel")
                if choice == "reload":
                    self.reload_from_disk(confirm=False)
                    return False
                if choice != "overwrite":
                    return False
                doc.save(overwrite=True)
        except gm.ValidationFailed as e:
            self.dlg.error("Not saved - please fix:", "\n".join("- " + p for p in e.problems)
                                 + "\n\nNothing was written.")
            return False
        except (OSError, gm.ConfigError) as e:
            self.dlg.error("Save failed", f"Nothing was changed.\n\n{e}")
            return False
        self.after_edit()
        self.set_message("Saved. Telling the daemon...", "muted")

        def done(r: gm.Reply):
            clean, text = gm.describe_reload(r)
            self.set_message(text.splitlines()[0], "ok" if clean else "warn")
            if not clean:
                self.dlg.warning("Saved, with a problem", text)
            self.update_buttons()

        self.bg(self.client.reload, done)
        return True

    def revert(self) -> None:
        self.reload_from_disk(confirm=True)

    def reload_from_disk(self, confirm: bool) -> None:
        if confirm and self.doc and self.doc.dirty:
            if not self.dlg.yesno("Revert", "Discard all unsaved changes and reload the "
                                                 "file from disk?"):
                return
        try:
            if self.doc:
                self.doc.revert()
            else:
                self.try_load()
                if self.doc is None:
                    raise gm.ConfigError(self.load_error)
        except gm.ConfigError as e:
            self.load_error = str(e)
            self.dlg.error("Can't reload the config", str(e))
            self.update_status()
            return
        self.load_error = ""
        self.invalid.clear()
        self.client = self.doc.client()
        self.test_msg_is_result = False
        self.refresh_all()
        self.set_message("Loaded from disk.")

    def on_close(self) -> None:
        self.apply_program()
        if self.doc and self.doc.dirty:
            ans = self.dlg.yesnocancel("Unsaved changes",
                                            "Save your changes before closing?")
            if ans is None:
                return
            if ans and not self.save():
                return
        self.close()

    def close(self) -> None:
        self.closing = True
        key, self.preview_key = self.preview_key, None
        if key and self.daemon_level != "down":
            try:
                self.client.led(key, "idle")  # short timeout; leave nothing glowing
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


# ---- smoke test -----------------------------------------------------------------


class _FakeKey:
    def __init__(self, keycode, state=0):
        self.keycode, self.state = keycode, state


def run_smoke(app: App) -> None:
    """Exercise the whole UI without ever showing, raising or focusing a window."""
    root = app.root

    def quiet(stage: str) -> None:
        wins = visible_windows_of_process()
        assert not wins, f"{stage}: this process has visible windows: {wins}"
        assert not foreground_is_ours(), f"{stage}: this process took the foreground"

    root.update()
    assert app.doc is not None, app.load_error
    quiet("startup")
    for name in gm.KEY_NAMES:
        app.select(name, focus=True)
        root.update()
        assert app.selected == name
    app.select("G1")
    app.move("G1", 1, 0)
    assert app.selected == "G4"
    for i in range(app.nb.index("end")):
        app.nb.select(i)
        root.update()
    quiet("keys and tabs")

    # every action type shows its frame and edits the model; revert afterwards
    app.nb.select(0)
    app.select("G3")
    for label in gm.ACTION_LABELS.values():
        app.v_type.set(label)
        app.on_type_selected()
        root.update()
    app.v_type.set(gm.ACTION_LABELS["keys"])
    app.on_type_selected()
    app.v_keys.set("ctrl+alt+f9")
    app.v_trigger.set("ctrl+alt+shift+f9")
    app.v_hex.set("#123456")
    root.update()
    assert app.doc.dirty
    # per-app actions: add, edit, switch scope, remove (stub dialogs answer for the user)
    app.dlg.answers["text"] = gm.SUGGESTED_APP
    app.add_app()
    assert app.sel_app == gm.SUGGESTED_APP and app.doc.get_apps("G3")
    app.v_type.set(gm.ACTION_LABELS["keys"])
    app.on_type_selected()
    app.v_keys.set("ctrl+alt+shift+f5")
    root.update()
    assert app.doc.get_action("G3", gm.SUGGESTED_APP)["keys"] == "ctrl+alt+shift+f5"
    app.v_app.set(APP_DEFAULT)
    app.on_app_selected()
    assert app.sel_app is None
    app.v_app.set(gm.SUGGESTED_APP)
    app.on_app_selected()
    app.remove_app()
    assert not app.doc.get_apps("G3") and app.sel_app is None
    app.v_hex.set("#zz")  # invalid input marks the field and blocks saving
    root.update()
    assert app.hex_entry.instate(["invalid"]) and app.invalid
    assert app.save() is False and app.dlg.calls[-1][0] == "error"
    app.reload_from_disk(confirm=False)
    root.update()
    assert not app.doc.dirty, "selecting/reverting must leave the document clean"

    # both themes, live, on every widget; the title bar call must not raise
    for dark in (False, True, False, True):
        app.set_dark(dark)
        root.update()
        assert app.theme.dark == dark and app.v_dark.get() == dark
        assert not gm.palette_problems(app.theme.p)
        for st in ("TButton", "TEntry", "TCombobox", "TNotebook.Tab", "TCheckbutton"):
            assert ttk.Style(root).lookup(st, "foreground"), st
        assert str(app.t_cmd.cget("background")) == app.theme.p["field"]
        assert str(root.cget("background")) == app.theme.p["bg"]
        pop = str(root.tk.call("ttk::combobox::PopdownWindow", str(app.type_box)))
        assert str(root.tk.call(pop + ".f.l", "cget", "-background")) == app.theme.p["field"]
        quiet(f"theme dark={dark}")

    # our own dialogs, withdrawn and driven by code
    real = RealDialogs(app, headless=True)

    def click(dlg, text):
        for w in walk(dlg):
            if isinstance(w, ttk.Button) and w.cget("text") == text:
                w.invoke()
                return
        raise AssertionError(text)

    real.driver = lambda d: click(d, "Reload")
    assert real.choice("t", "m", [("Overwrite", "overwrite"), ("Reload", "reload"),
                                  ("Cancel", "cancel")], "cancel") == "reload"
    real.driver = lambda d: (d._entry_var.set("firefox.exe"), d._ok())
    assert real.text("t", "m", "x") == "firefox.exe"
    real.driver = lambda d: (d._press(_FakeKey(0x11)), d._press(_FakeKey(0x77)))
    assert real.record("t") == "ctrl+f8"
    real.driver = None
    assert real.choice("t", "m", [("A", "a")], "a") in ("a",)
    quiet("dialogs")

    # window layout tab with a fake FancyZones reading (no real arranger, no real windows)
    app.nb.select(app.tab_layout)
    deadline = time.monotonic() + 5
    while app.snapshot is None and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    assert app.snapshot is not None, app.snap_error
    app.draw_layout()
    assert len(app.tiles) == 3 + 4 + 3 + 2
    editable = app.editable_keys()
    assert ("PHL01EA", 0) not in editable and ("DEL4080", 0) in editable
    app.select_tile(("DEL4080", 1))
    app.v_prog.set("C:\\Program Files\\Microsoft VS Code\\Code - Insiders.exe")
    app.apply_program()
    assert app.doc.get_slot("DEL4080", "{aaa}", 1) == "Code - Insiders.exe"
    app.select_tile(("DEL4080", 2))
    app.v_prog.set("Code - Insiders.exe")
    app.apply_program()
    assert app.doc.get_slots("DEL4080", "{aaa}") == {1: "Code - Insiders.exe",
                                                      2: "Code - Insiders.exe"}
    assert "Code - Insiders.exe has 2 tiles" in app.tile_usage.cget("text")
    for d in ("left", "right", "up", "down"):
        app.move_tile(d)
    app.step_tile(1)
    app.step_tile(-1)
    app.select_tile(("PHL01EA", 0))  # ignored monitor: selectable but not editable
    assert not app.sel_meta()["editable"]
    app.v_prog.set("x.exe")
    app.apply_program()
    assert app.doc.get_slots("PHL01EA", "{ccc}") == {}
    app.select_tile(("DEL4080", 2))
    app.clear_tile()
    assert app.doc.get_slots("DEL4080", "{aaa}") == {1: "Code - Insiders.exe"}
    app.select_tile(("SAM0BC9", 3))  # a tiny tile
    app.v_prog.set("firefox.exe")
    app.apply_program()
    app.refresh_snapshot()  # keeps unsaved edits
    deadline = time.monotonic() + 5
    while app.snap_loading and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    assert app.doc.get_slot("SAM0BC9", "{bbb}", 3) == "firefox.exe"
    app.dlg.answers["yesno"] = True
    app.clear_monitor()
    assert app.doc.get_slots("SAM0BC9", "{bbb}") == {}
    assert app.doc.dirty and "slots" in app.doc.data["arrange"]
    for dark in (True, False, True):  # redraw in both themes at a few canvas sizes
        app.set_dark(dark)
        for w, h in ((520, 250), (140, 90), (900, 600)):
            app.cv.configure(width=w, height=h)
            root.update_idletasks()
            app.draw_layout()
    app.on_tidy(gm.Reply(True, 200, {"actions": ["a -> zone 1", "b -> zone 2"], "moves": 2,
                                     "windows": 5, "overlapping": 0, "dry_run": True}), True)
    assert "a -> zone 1" in app.t_result.get("1.0", "end")
    app.on_tidy(gm.Reply(False, 0, None, "daemon not reachable"), False)
    assert "Failed" in app.t_result.get("1.0", "end")
    assert app.tidy_btn.instate(["disabled"])  # unsaved changes
    app.dlg.calls.clear()
    app.tidy(False)  # refuses while dirty or daemon down: never reaches the daemon
    assert not app.dlg.calls
    app.reload_from_disk(confirm=False)
    assert not app.doc.dirty
    quiet("layout tab")

    # one health round trip through the worker queue
    deadline = time.monotonic() + 5
    while not app.health_seen and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    assert app.health_seen, "no health result arrived"
    assert not app.doc.dirty
    quiet("end")
    app.close()
    print("smoke ok (no window shown, focus never taken)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G-key macro and lighting editor")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--smoke", action="store_true",
                    help="build the window hidden, exercise it, exit 0 (no config writes)")
    ap.add_argument("--settings", help="GUI settings file (default: %%LOCALAPPDATA%%\\gkeys-gui)")
    args = ap.parse_args(argv)
    enable_dpi_awareness()
    prev_fg = foreground_window()
    root = tk.Tk()
    root.withdraw()
    if args.smoke:
        root.update_idletasks()
        restore_foreground(prev_fg)
    settings = args.settings or (None if args.smoke else gm.default_settings_path())
    if not args.smoke:
        # pythonw has no console: show unexpected errors instead of dying silently
        def report(exc, val, tb):
            import traceback
            text = "".join(traceback.format_exception(exc, val, tb))
            try:
                messagebox.showerror("Unexpected error", text[-1500:], parent=root)
            except tk.TclError:
                pass
        root.report_callback_exception = report
    try:
        app = App(root, args.config, headless=args.smoke, settings_path=settings)
    except Exception:  # noqa: BLE001
        if args.smoke:
            raise
        import traceback
        messagebox.showerror("G-key editor failed to start", traceback.format_exc()[-1500:])
        return 1
    if args.smoke:
        try:
            run_smoke(app)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                root.destroy()
            except tk.TclError:
                pass
            return 1
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
