"""Tests for gui_model (no display, no real daemon, no real config).

Run from this folder:  .venv\\Scripts\\python -m unittest test_gui_model
"""

import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gui_model as gm

SAMPLE = {
    "host": "127.0.0.1",
    "port": 47811,
    "fps": 30,
    "device_model_contains": "K95",
    "layer_priority": 200,
    "colors": {"running": [0, 120, 255], "success": [0, 255, 60],
               "failed": [255, 0, 0], "active": [0, 220, 200]},
    "breathing_period_s": 1.6,
    "breathing_min": 0.15,
    "success_hold_s": 10,
    "failed_hold_s": 0,
    "fade_s": 1.5,
    "keys": {
        "G1": {"label": "Tidy windows", "color": [0, 80, 255],
               "trigger": "ctrl+alt+shift+f12", "action": {"type": "arrange"},
               "future_field": {"keep": "me"}},
        "G10": {"label": "Build", "color": [0, 60, 15],
                "action": {"type": "keys", "keys": "mediaprev"},
                "apps": {"Code - Insiders.exe": {"type": "keys", "keys": "ctrl+alt+shift+f5"}}},
    },
    "arrange": {"led_key": "G1", "ignore_monitors": ["PHL01EA"],
                "fill_order": ["SAM0BC9", "DEL4080"], "rules": [{"process": "x.exe", "ignore": True}]},
    "unknown_top_level": [1, 2, 3],
}


def rb(path):
    with open(path, "rb") as f:
        return f.read()


class TempConfig(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gk test ")  # a space, like the real path
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "config.json")
        self.write(SAMPLE)

    def write(self, obj, text=None):
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(text if text is not None else json.dumps(obj, indent=4))

    def read(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def doc(self):
        return gm.ConfigDoc.load(self.path)


class FormatTests(unittest.TestCase):
    def test_colors_on_one_line(self):
        text = gm.dumps({"colors": {"a": [0, 120, 255]}})
        self.assertIn('"a": [0, 120, 255]', text)
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('\n  "colors": {\n    "a"', text)  # indent 2

    def test_roundtrip(self):
        for obj in (SAMPLE, {"a": [], "b": {}, "c": "ü€\n\"q\"", "d": [[0, 1], [2]], "e": None,
                             "f": [{"x": 1}], "g": ["x" * 200], "h": 1.5, "i": True}):
            self.assertEqual(json.loads(gm.dumps(obj)), obj)

    def test_long_list_wraps(self):
        text = gm.dumps({"command": ["C:\\Program Files\\" + "x" * 90, "arg"]})
        self.assertGreater(text.count("\n"), 3)

    def test_non_ascii_kept(self):
        self.assertIn("Päivä", gm.dumps({"label": "Päivä"}))


class ColorTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(gm.parse_color("#0078ff"), [0, 120, 255])
        self.assertEqual(gm.parse_color("0078FF"), [0, 120, 255])
        self.assertEqual(gm.parse_color("#fa0"), [255, 170, 0])
        self.assertEqual(gm.parse_color("0, 120, 255"), [0, 120, 255])
        self.assertIsNone(gm.parse_color("  "))
        for bad in ("#12", "#gggggg", "1,2", "1,2,300", "red"):
            with self.assertRaises(ValueError):
                gm.parse_color(bad)

    def test_hex(self):
        self.assertEqual(gm.color_hex([0, 120, 255]), "#0078ff")

    def test_contrast(self):
        self.assertEqual(gm.text_color_for([255, 255, 0]), "#000000")
        self.assertEqual(gm.text_color_for([0, 0, 120]), "#ffffff")
        self.assertEqual(gm.text_color_for([0, 255, 60]), "#000000")
        self.assertEqual(gm.text_color_for([150, 0, 255]), "#ffffff")
        for c in ([255, 100, 0], [0, 80, 255], [70, 0, 0], [128, 128, 128], [0, 220, 220]):
            fg = (0, 0, 0) if gm.text_color_for(c) == "#000000" else (255, 255, 255)
            self.assertGreaterEqual(gm.contrast_ratio(c, fg), 4.5, c)

    def test_numbers(self):
        s = gm.SETTINGS_BY_NAME
        self.assertEqual(gm.parse_number("10", s["success_hold_s"]), 10)
        self.assertIsInstance(gm.parse_number("10.00", s["success_hold_s"]), int)
        self.assertEqual(gm.parse_number("1,6", s["breathing_period_s"]), 1.6)
        self.assertEqual(gm.parse_number("30", s["fps"]), 30)
        for name, bad in (("fps", "30.5"), ("fps", "0"), ("fps", "abc"), ("fps", ""),
                          ("layer_priority", "256"), ("breathing_min", "1.5"),
                          ("breathing_period_s", "nan"), ("breathing_period_s", "inf")):
            with self.assertRaises(ValueError, msg=(name, bad)):
                gm.parse_number(bad, s[name])


class ComboTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(gm.normalize_combo("Alt+Ctrl+F5"), "ctrl+alt+f5")
        self.assertEqual(gm.normalize_combo("shift + win + a"), "shift+win+a")
        self.assertEqual(gm.normalize_combo("mediaplay"), "mediaplay")
        with self.assertRaises(ValueError):
            gm.normalize_combo("ctrl+")

    def test_every_token_parses(self):
        for vk in range(256):
            tok = gm.vk_to_token(vk)
            if tok:
                gm.parse_combo("ctrl+" + tok)  # must not raise

    def test_recorder(self):
        r = gm.ComboRecorder()
        self.assertIsNone(r.press(0x11))  # ctrl
        self.assertIsNone(r.press(0x12))  # alt
        self.assertIsNone(r.press(0x10))  # shift
        self.assertEqual(r.press(0x7B), "ctrl+alt+shift+f12")

    def test_recorder_win_and_state_bits(self):
        r = gm.ComboRecorder()
        r.press(0x5B)
        r.press(0x11)
        self.assertEqual(r.press(0x31), "ctrl+win+1")
        r = gm.ComboRecorder()
        self.assertEqual(r.press(0x41, 0x4 | 0x1), "ctrl+shift+a")
        r = gm.ComboRecorder()
        self.assertEqual(r.press(0x41, 0x20000), "alt+a")

    def test_recorder_release_and_unsupported(self):
        r = gm.ComboRecorder()
        r.press(0x11)
        r.release(0x11)
        self.assertEqual(r.press(0x70), "f1")
        r = gm.ComboRecorder()
        self.assertIsNone(r.press(0x65))  # numpad 5: not supported
        self.assertIn("can't", r.message)
        self.assertEqual(r.press(0xB3, 0), "mediaplay")


class LoadTests(TempConfig):
    def test_missing_file(self):
        with self.assertRaises(gm.ConfigError):
            gm.ConfigDoc.load(os.path.join(self.dir, "nope.json"))

    def test_corrupt_file_not_touched(self):
        self.write(None, "{ not json,")
        with self.assertRaises(gm.ConfigError) as cm:
            self.doc()
        self.assertIn("line 1", str(cm.exception))
        with open(self.path) as f:
            self.assertEqual(f.read(), "{ not json,")

    def test_not_object_and_nan(self):
        for text in ("[1, 2]", '{"fps": NaN}', "\xff\xfe"):
            self.write(None, text)
            with self.assertRaises(gm.ConfigError):
                self.doc()

    def test_bom_accepted(self):
        with open(self.path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps(SAMPLE).encode())
        self.assertFalse(self.doc().dirty is None)

    def test_clean_after_load(self):
        d = self.doc()
        self.assertFalse(d.dirty)
        self.assertEqual(d.validate(), [])
        self.assertEqual(d.port, 47811)

    def test_host_port_fallback(self):
        d = self.doc()
        d.data["host"] = "0.0.0.0"
        d.data["port"] = "x"
        self.assertEqual((d.host, d.port), ("127.0.0.1", 47800))


class EditTests(TempConfig):
    def test_select_like_noop_edits_keep_clean(self):
        d = self.doc()
        # what the GUI does on load: re-apply nothing, or equal values
        self.assertFalse(d.update_key("G1", label="Tidy windows", color=[0, 80, 255],
                                      trigger="ctrl+alt+shift+f12", action={"type": "arrange"}))
        self.assertFalse(d.update_key("G2", label="", color=None, trigger="",
                                      action={"type": "none"}, apps=None))
        self.assertNotIn("G2", d.data["keys"])
        self.assertFalse(d.dirty)

    def test_edit_new_key_inserted_in_order(self):
        d = self.doc()
        self.assertTrue(d.update_key("G5", label="Mid", color=[1, 2, 3]))
        self.assertEqual(list(d.data["keys"]), ["G1", "G5", "G10"])
        self.assertTrue(d.dirty)
        self.assertTrue(d.key_dirty("G5"))
        self.assertFalse(d.key_dirty("G1"))

    def test_clearing_new_key_removes_it(self):
        d = self.doc()
        d.update_key("G5", label="x")
        d.update_key("G5", label="")
        self.assertNotIn("G5", d.data["keys"])
        self.assertFalse(d.dirty)

    def test_clear_key_removes_existing_and_is_undoable(self):
        d = self.doc()
        self.assertFalse(d.is_key_clear("G10"))
        self.assertTrue(d.is_key_clear("G2"))
        self.assertTrue(d.clear_key("G10"))
        self.assertEqual(d.data["keys"]["G10"], {"color": [0, 0, 0]})
        self.assertTrue(d.is_key_clear("G10"))
        self.assertFalse(d.clear_key("G10"))
        d.save()
        self.assertEqual(self.read()["keys"]["G10"], {"color": [0, 0, 0]})
        self.assertTrue(d.undo())
        self.assertEqual(d.data["keys"]["G10"], SAMPLE["keys"]["G10"])
        self.assertFalse(d.is_key_clear("G10"))
        with self.assertRaises(KeyError):
            d.clear_key("G99")

    def test_unknown_fields_and_order_preserved(self):
        d = self.doc()
        d.update_key("G1", label="Layouts")
        e = d.data["keys"]["G1"]
        self.assertEqual(list(e), ["label", "color", "trigger", "action", "future_field"])
        self.assertEqual(e["future_field"], {"keep": "me"})

    def test_action_switch_and_extras(self):
        d = self.doc()
        d.data["keys"]["G1"]["action"] = {"type": "keys", "keys": "a", "note": "n"}
        d.update_key("G1", action={"type": "keys", "keys": "ctrl+b"})
        self.assertEqual(d.data["keys"]["G1"]["action"],
                         {"type": "keys", "keys": "ctrl+b", "note": "n"})
        d.update_key("G1", action={"type": "run", "command": ["a.exe", "x"], "cwd": ""})
        self.assertEqual(d.data["keys"]["G1"]["action"], {"type": "run", "command": ["a.exe", "x"]})
        d.update_key("G1", action={"type": "none"})
        self.assertNotIn("action", d.data["keys"]["G1"])

    def test_arrange_keep_active_on_top_stored_only_when_on(self):
        d = self.doc()
        d.update_key("G1", action={"type": "arrange", "keep_active_on_top": True})
        self.assertEqual(d.data["keys"]["G1"]["action"],
                         {"type": "arrange", "keep_active_on_top": True})
        self.assertEqual(d.get_action("G1"), {"type": "arrange", "keep_active_on_top": True})
        d.update_key("G1", action={"type": "arrange", "keep_active_on_top": False})
        self.assertEqual(d.data["keys"]["G1"]["action"], {"type": "arrange"})

    def test_color_clear_and_trigger_strip(self):
        d = self.doc()
        d.update_key("G1", color=None, trigger="  ctrl+alt+f9 ")
        self.assertNotIn("color", d.data["keys"]["G1"])
        self.assertEqual(d.data["keys"]["G1"]["trigger"], "ctrl+alt+f9")

    def test_bad_names(self):
        d = self.doc()
        with self.assertRaises(KeyError):
            d.update_key("G99", label="x")
        with self.assertRaises(KeyError):
            d.update_key("G1", bogus=1)

    def test_apply_row(self):
        d = self.doc()
        self.assertEqual(gm.row_keys("G10"), ["G10", "G11", "G12"])
        self.assertEqual(d.apply_color_to_row("G10"), ["G11", "G12"])
        self.assertEqual(d.key_color("G12"), [0, 60, 15])
        self.assertEqual(d.apply_color_to_row("G10"), [])
        d.update_key("G10", color=None)
        self.assertEqual(sorted(d.apply_color_to_row("G10")), ["G11", "G12"])
        self.assertIsNone(d.key_color("G11"))

    def test_keys_not_object(self):
        d = self.doc()
        d.data["keys"] = []
        with self.assertRaises(gm.ConfigError):
            d.update_key("G1", label="x")

    def test_settings(self):
        d = self.doc()
        self.assertFalse(d.set_setting("fps", 30))
        self.assertTrue(d.set_setting("fps", 60))
        self.assertTrue(d.set_setting("success_hold_s", 2.5))
        self.assertTrue(d.set_state_color("failed", [200, 0, 0]))
        self.assertFalse(d.set_state_color("failed", [200, 0, 0]))
        self.assertEqual(d.get_state_color("failed"), [200, 0, 0])
        self.assertTrue(d.dirty)

    def test_missing_setting_defaults_not_written(self):
        d = self.doc()
        del d.data["fade_s"]
        d._set_baseline(b"")
        self.assertEqual(d.get_setting("fade_s"), 1.5)
        self.assertFalse(d.set_setting("fade_s", 1.5))
        self.assertNotIn("fade_s", d.data)

    def test_apps(self):
        d = self.doc()
        self.assertEqual(list(d.get_apps("G10")), ["Code - Insiders.exe"])
        self.assertEqual(d.get_action("G10", "Code - Insiders.exe")["keys"], "ctrl+alt+shift+f5")
        self.assertEqual(d.get_action("G10")["keys"], "mediaprev")
        self.assertEqual(d.add_app("G10", "firefox.exe"), "firefox.exe")
        with self.assertRaises(ValueError):
            d.add_app("G10", "FIREFOX.EXE")
        with self.assertRaises(ValueError):
            d.add_app("G10", "C:\\x\\y.exe")
        with self.assertRaises(ValueError):
            d.add_app("G10", " ")
        # explicit "do nothing in this app" is kept
        self.assertEqual(d.data["keys"]["G10"]["apps"]["firefox.exe"], {"type": "none"})
        self.assertTrue(d.set_action("G10", "firefox.exe", {"type": "open", "target": "https://x.y"}))
        self.assertFalse(d.set_action("G10", "firefox.exe", {"type": "open", "target": "https://x.y"}))
        self.assertEqual(d.data["keys"]["G10"]["apps"]["firefox.exe"],
                         {"type": "open", "target": "https://x.y"})
        self.assertTrue(d.set_action("G10", "firefox.exe", {"type": "none"}))
        self.assertEqual(d.data["keys"]["G10"]["apps"]["firefox.exe"], {"type": "none"})
        # untouched app entry and its key order survive
        self.assertEqual(list(d.data["keys"]["G10"]["apps"]), ["Code - Insiders.exe", "firefox.exe"])
        self.assertTrue(d.remove_app("G10", "firefox.exe"))
        self.assertTrue(d.remove_app("G10", "Code - Insiders.exe"))
        self.assertNotIn("apps", d.data["keys"]["G10"])
        self.assertFalse(d.remove_app("G10", "nope.exe"))
        with self.assertRaises(KeyError):
            d.set_action("G10", "nope.exe", {"type": "none"})
        d.revert()
        self.assertFalse(d.dirty)
        self.assertTrue(d.has_any_action("G10"))
        self.assertFalse(d.has_any_action("G5"))

    def test_apps_default_action_unaffected(self):
        d = self.doc()
        d.set_action("G10", None, {"type": "keys", "keys": "mediaplay"})
        self.assertEqual(d.data["keys"]["G10"]["action"]["keys"], "mediaplay")
        self.assertIn("apps", d.data["keys"]["G10"])


class DuplicateTests(TempConfig):
    def test_duplicates(self):
        d = self.doc()
        self.assertEqual(d.duplicate_triggers(), {})
        d.update_key("G2", trigger="Alt+Shift+Ctrl+F12")  # same combo, other spelling
        self.assertEqual(d.duplicate_triggers(), {"G1": ["G2"], "G2": ["G1"]})
        self.assertTrue(any("already used" in p for p in d.validate()))

    def test_arrange_hotkey_counts(self):
        d = self.doc()
        d.data["arrange"]["hotkey"] = "ctrl+alt+shift+f12"
        self.assertIn("arrange.hotkey", d.duplicate_triggers()["G1"])

    def test_invalid_trigger_ignored_by_dup_check(self):
        d = self.doc()
        d.update_key("G2", trigger="ctrl+")
        self.assertEqual(d.duplicate_triggers(), {})
        self.assertTrue(d.validate())


class SaveTests(TempConfig):
    def test_save_roundtrip_atomic_and_backup(self):
        d = self.doc()
        original = rb(self.path)
        d.update_key("G2", label="Two", color=[1, 2, 3])
        d.set_setting("fps", 45)
        d.save()
        saved = rb(self.path).decode("utf-8")
        self.assertEqual(rb(self.path + ".bak"), original)
        self.assertTrue(saved.endswith("}\n"))
        self.assertIn('"color": [1, 2, 3]', saved)
        data = json.loads(saved)
        self.assertEqual(data["fps"], 45)
        self.assertEqual(data["unknown_top_level"], [1, 2, 3])
        self.assertEqual(data["keys"]["G1"]["future_field"], {"keep": "me"})
        self.assertEqual(list(data), list(SAMPLE))  # top-level order
        self.assertFalse(d.dirty)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])
        self.assertFalse(d.disk_changed())

    def test_invalid_not_written(self):
        d = self.doc()
        before = rb(self.path)
        d.update_key("G2", trigger="ctrl+")
        with self.assertRaises(gm.ValidationFailed) as cm:
            d.save()
        self.assertTrue(any("G2" in p for p in cm.exception.problems))
        self.assertEqual(rb(self.path), before)
        self.assertFalse(os.path.exists(self.path + ".bak"))

    def test_invalid_apps_not_written(self):
        d = self.doc()
        d.update_key("G10", action={"type": "keys", "keys": ""})
        with self.assertRaises(gm.ValidationFailed):
            d.save()

    def test_conflict(self):
        d = self.doc()
        d.update_key("G2", label="mine")
        other = dict(SAMPLE)
        other["fps"] = 99
        self.write(other)
        self.assertTrue(d.disk_changed())
        with self.assertRaises(gm.ConflictError):
            d.save()
        self.assertEqual(self.read()["fps"], 99)  # untouched
        d.save(overwrite=True)
        self.assertEqual(self.read()["fps"], 30)
        self.assertEqual(json.loads(rb(self.path + ".bak"))["fps"], 99)

    def test_deleted_file_is_conflict(self):
        d = self.doc()
        d.update_key("G2", label="x")
        os.unlink(self.path)
        self.assertTrue(d.disk_changed())
        with self.assertRaises(gm.ConflictError):
            d.save()
        self.assertFalse(os.path.exists(self.path))
        d.save(overwrite=True)  # recreates it
        self.assertEqual(self.read()["keys"]["G2"]["label"], "x")

    def test_revert(self):
        d = self.doc()
        d.update_key("G2", label="x")
        d.revert()
        self.assertFalse(d.dirty)
        self.assertNotIn("G2", d.data["keys"])
        self.write(None, "garbage")
        d.update_key("G2", label="y")
        with self.assertRaises(gm.ConfigError):
            d.revert()
        self.assertEqual(d.data["keys"]["G2"]["label"], "y")  # state kept

    def test_crlf_preserved(self):
        self.write(None, json.dumps(SAMPLE, indent=2).replace("\n", "\r\n"))
        d = self.doc()
        d.update_key("G2", label="x")
        d.save()
        raw = rb(self.path)
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_failed_replace_cleans_temp(self):
        d = self.doc()
        d.update_key("G2", label="x")
        real = os.replace

        def boom(*a):
            raise OSError("disk says no")
        os.replace = boom
        try:
            with self.assertRaises(OSError):
                d.save()
        finally:
            os.replace = real
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])
        self.assertEqual(self.read(), SAMPLE)
        self.assertTrue(d.dirty)


class FakeDaemon(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), self._handler())
        self.requests = []
        self.reply = {}  # (method, path) -> (status, body)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def _handler(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"null") if n else None
                outer.requests.append((self.command, self.path, body, dict(self.headers)))
                status, data = outer.reply.get((self.command, self.path), (200, {"ok": True}))
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _do

        return H

    @property
    def port(self):
        return self.server_address[1]


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeDaemon()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = gm.DaemonClient("127.0.0.1", self.srv.port, timeout=2)

    def test_health(self):
        self.srv.reply[("GET", "/health")] = (200, {"connected": True, "device": "K95 RGB",
                                                    "gkeys": [1], "macro_keys": True})
        r = self.c.health()
        self.assertTrue(r.ok)
        self.assertEqual(gm.describe_health(r)[0], "ok")
        self.assertIn("K95 RGB", gm.describe_health(r)[1])
        self.assertIn("presses: on", gm.describe_health(r)[1])

    def test_health_macro_keys_variants(self):
        r = gm.Reply(True, 200, {"connected": True, "device": "K95", "macro_keys": False})
        self.assertEqual(gm.describe_health(r)[0], "warn")
        self.assertIn("off", gm.describe_health(r)[1])
        r = gm.Reply(True, 200, {"connected": True, "device": "K95"})
        self.assertIn("unknown", gm.describe_health(r)[1])
        r = gm.Reply(True, 200, {"connected": False})
        self.assertEqual(gm.describe_health(r)[0], "warn")

    def test_led_clear_state_and_no_origin(self):
        self.assertTrue(self.c.led("G10", "active", [1, 2, 3]).ok)
        self.assertTrue(self.c.led("G10", "idle").ok)
        self.assertTrue(self.c.clear().ok)
        self.assertTrue(self.c.state().ok)
        m, p, body, headers = self.srv.requests[0]
        self.assertEqual((m, p, body), ("POST", "/led", {"key": "G10", "state": "active",
                                                         "color": [1, 2, 3]}))
        self.assertNotIn("Origin", headers)
        self.assertEqual(self.srv.requests[1][2], {"key": "G10", "state": "idle"})
        self.assertEqual(self.srv.requests[2][:3], ("POST", "/clear", {}))

    def test_macro_with_and_without_app(self):
        self.c.macro("G1")
        self.c.macro("G10", "Code - Insiders.exe")
        self.assertEqual(self.srv.requests[0][2], {"key": "G1"})
        self.assertEqual(self.srv.requests[1][2], {"key": "G10", "app": "Code - Insiders.exe"})

    def test_reload_ok_warnings_and_error(self):
        self.srv.reply[("POST", "/reload")] = (200, {"ok": True, "warnings": ["port changed"]})
        r = self.c.reload()
        self.assertEqual(r.warnings, ["port changed"])
        clean, text = gm.describe_reload(r)
        self.assertFalse(clean)
        self.assertIn("port changed", text)
        self.srv.reply[("POST", "/reload")] = (400, {"error": "bad colors"})
        r = self.c.reload()
        self.assertFalse(r.ok)
        self.assertEqual((r.status, r.error), (400, "bad colors"))
        self.assertIn("bad colors", gm.describe_reload(r)[1])
        self.srv.reply[("POST", "/reload")] = (200, {"ok": True, "warnings": []})
        self.assertTrue(gm.describe_reload(self.c.reload())[0])

    def test_http_error_without_json(self):
        self.srv.reply[("POST", "/macro")] = (500, "x")
        r = self.c.macro("G1")
        self.assertFalse(r.ok)
        self.assertEqual(r.status, 500)

    def test_daemon_down(self):
        port = self.srv.port
        self.srv.shutdown()
        self.srv.server_close()
        r = gm.DaemonClient("127.0.0.1", port, timeout=0.5).health()
        self.assertFalse(r.ok)
        self.assertEqual(r.status, 0)
        self.assertEqual(gm.describe_health(r)[0], "down")
        self.assertTrue(gm.describe_reload(r)[0])
        self.setUp()  # so cleanups have something valid to close

    def test_timeout(self):
        done = threading.Event()

        class Slow(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                done.wait(3)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(done.set)
        r = gm.DaemonClient("127.0.0.1", srv.server_address[1], timeout=0.3).health()
        self.assertFalse(r.ok)


class KeyNameTests(unittest.TestCase):
    def test_grid(self):
        self.assertEqual(len(gm.KEY_NAMES), 18)
        self.assertEqual((gm.key_row("G1"), gm.key_col("G1")), (0, 0))
        self.assertEqual((gm.key_row("G6"), gm.key_col("G6")), (1, 2))
        self.assertEqual((gm.key_row("G18"), gm.key_col("G18")), (5, 2))
        self.assertEqual(gm.row_keys("G4"), ["G4", "G5", "G6"])


class PaletteTests(unittest.TestCase):
    def test_palettes_meet_contrast_rules(self):
        self.assertEqual(set(gm.PALETTES), {"dark", "light"})
        for name, p in gm.PALETTES.items():
            self.assertEqual(gm.palette_problems(p), [], name)

    def test_same_keys_and_valid_colors(self):
        self.assertEqual(set(gm.PALETTES["dark"]), set(gm.PALETTES["light"]))
        for p in gm.PALETTES.values():
            for k, v in p.items():
                self.assertRegex(v, r"^#[0-9a-f]{6}$", k)

    def test_every_listed_pair_exists(self):
        keys = set(gm.PALETTES["dark"])
        for a, b in gm.TEXT_PAIRS + gm.UI_PAIRS:
            self.assertIn(a, keys)
            self.assertIn(b, keys)

    def test_checker_catches_bad_palette(self):
        bad = dict(gm.PALETTES["dark"], fg="#222222")
        self.assertTrue(gm.palette_problems(bad))

    def test_tile_text_always_readable(self):
        worst = 99.0
        for r in range(0, 256, 15):
            for g in range(0, 256, 15):
                for b in range(0, 256, 15):
                    c = (r, g, b)
                    fg = (0, 0, 0) if gm.text_color_for(c) == "#000000" else (255, 255, 255)
                    worst = min(worst, gm.contrast_ratio(c, fg))
        self.assertGreaterEqual(worst, 4.5)

    def test_dark_is_darker(self):
        d, l = gm.PALETTES["dark"], gm.PALETTES["light"]
        self.assertLess(gm.luminance(gm.hex_to_rgb(d["bg"])), gm.luminance(gm.hex_to_rgb(l["bg"])))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gk settings ")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "sub dir", "settings.json")

    def test_missing_means_dark(self):
        self.assertEqual(gm.load_settings(self.path), {})
        self.assertTrue(gm.dark_mode(gm.load_settings(self.path)))
        self.assertEqual(gm.load_settings(None), {})

    def test_corrupt_means_dark(self):
        os.makedirs(os.path.dirname(self.path))
        for text in ("{ nope", "[1, 2]", '"dark"', "", "\x00\x01"):
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)
            self.assertTrue(gm.dark_mode(gm.load_settings(self.path)), text)

    def test_wrong_type_means_dark(self):
        for v in ("no", 0, None, [], "false"):
            self.assertTrue(gm.dark_mode({"dark_mode": v}), v)
        self.assertFalse(gm.dark_mode({"dark_mode": False}))
        self.assertTrue(gm.dark_mode({"dark_mode": True}))

    def test_save_load_roundtrip_creates_folder(self):
        self.assertTrue(gm.save_settings(self.path, {"dark_mode": False, "other": 1}))
        self.assertEqual(gm.load_settings(self.path), {"dark_mode": False, "other": 1})
        self.assertFalse(gm.dark_mode(gm.load_settings(self.path)))
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.path))
                          if f.endswith(".tmp")], [])
        self.assertTrue(gm.save_settings(self.path, {"dark_mode": True}))
        self.assertTrue(gm.dark_mode(gm.load_settings(self.path)))

    def test_unwritable_is_quiet(self):
        blocker = os.path.join(self.dir, "file")
        with open(blocker, "w") as f:
            f.write("x")
        self.assertFalse(gm.save_settings(os.path.join(blocker, "settings.json"),
                                          {"dark_mode": False}))
        self.assertFalse(gm.save_settings(None, {"dark_mode": False}))

    def test_replace_failure_is_quiet_and_cleans_up(self):
        os.makedirs(os.path.dirname(self.path))
        real = os.replace

        def boom(*a):
            raise PermissionError("locked")
        os.replace = boom
        try:
            self.assertFalse(gm.save_settings(self.path, {"dark_mode": False}))
        finally:
            os.replace = real
        self.assertEqual(os.listdir(os.path.dirname(self.path)), [])

    def test_default_path_is_per_user_not_config(self):
        old = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = self.dir
        try:
            self.assertEqual(gm.default_settings_path(),
                             os.path.join(self.dir, "gkeys-gui", "settings.json"))
        finally:
            if old is None:
                del os.environ["LOCALAPPDATA"]
            else:
                os.environ["LOCALAPPDATA"] = old


class ProgramTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(gm.normalize_program(r'"C:\Program Files\Code\Code - Insiders.exe"'),
                         "Code - Insiders.exe")
        self.assertEqual(gm.normalize_program("/usr/bin/x.exe"), "x.exe")
        self.assertEqual(gm.normalize_program("  firefox.exe "), "firefox.exe")
        for empty in ("", "  ", None, "Any program", "any PROGRAM", 5, "C:\\dir\\"):
            self.assertIsNone(gm.normalize_program(empty), empty)

    def test_merge(self):
        out = gm.merge_programs(["Code.exe", "firefox.exe"], ["FIREFOX.EXE", "b.exe", "a.exe"],
                                "zed.exe")
        self.assertEqual(out, ["Code.exe", "firefox.exe", "a.exe", "b.exe", "zed.exe"])
        self.assertEqual(gm.merge_programs([], [], "x.exe"), ["x.exe"])
        self.assertEqual(gm.merge_programs(None, None, None), [])
        self.assertEqual(gm.merge_programs(["a.exe"], [], "A.EXE"), ["a.exe"])

    def test_usage(self):
        self.assertEqual(gm.program_usage({0: "a.exe", 2: "A.exe", 1: "b.exe", 5: "a.EXE"}),
                         {"a.exe": [1, 3, 6]})
        self.assertEqual(gm.program_usage({0: "a.exe", 1: "b.exe"}), {})
        self.assertEqual(gm.program_usage({}), {})


class SlotTests(TempConfig):
    M, L = "DEL4080", "{aaa}"

    def test_set_get_and_roundtrip(self):
        d = self.doc()
        self.assertEqual(d.get_slots(self.M, self.L), {})
        self.assertTrue(d.set_slot(self.M, self.L, 0, "Code - Insiders.exe"))
        self.assertFalse(d.set_slot(self.M, self.L, 0, "Code - Insiders.exe"))
        self.assertTrue(d.set_slot(self.M, self.L, 1, r"C:\x\Code - Insiders.exe"))
        self.assertEqual(d.data["arrange"]["slots"],
                         {self.M: {self.L: {"0": "Code - Insiders.exe",
                                            "1": "Code - Insiders.exe"}}})
        self.assertEqual(d.get_slot(self.M, self.L, 1), "Code - Insiders.exe")
        self.assertEqual(d.validate(), [])
        d.save()
        again = self.doc()
        self.assertEqual(again.get_slots(self.M, self.L), {0: "Code - Insiders.exe",
                                                          1: "Code - Insiders.exe"})
        self.assertFalse(again.dirty)
        self.assertEqual(self.read()["arrange"]["fill_order"], SAMPLE["arrange"]["fill_order"])

    def test_other_layouts_and_monitors_preserved(self):
        d = self.doc()
        d.data["arrange"]["slots"] = {
            "DEL4080": {"{aaa}": {"0": "a.exe"}, "{other}": {"2": "keep.exe"}},
            "GONE123": {"rows:3": {"1": "away.exe"}},
        }
        d._set_baseline(b"")
        d.set_slot("DEL4080", "{aaa}", 0, None)
        d.set_slot("DEL4080", "{aaa}", 3, "new.exe")
        s = d.data["arrange"]["slots"]
        self.assertEqual(s["DEL4080"], {"{other}": {"2": "keep.exe"}, "{aaa}": {"3": "new.exe"}})
        self.assertEqual(s["GONE123"], {"rows:3": {"1": "away.exe"}})
        self.assertEqual(d.clear_layout_slots("DEL4080", "{aaa}"), 1)
        self.assertEqual(d.data["arrange"]["slots"]["DEL4080"], {"{other}": {"2": "keep.exe"}})
        self.assertEqual(d.data["arrange"]["slots"]["GONE123"], {"rows:3": {"1": "away.exe"}})

    def test_empty_containers_removed(self):
        d = self.doc()
        d.set_slot(self.M, self.L, 0, "a.exe")
        self.assertTrue(d.set_slot(self.M, self.L, 0, ""))
        self.assertNotIn("slots", d.data["arrange"])
        self.assertIn("arrange", d.data)
        self.assertFalse(d.dirty)
        d.set_slot(self.M, self.L, 0, "a.exe")
        d.set_slot("OTHER", "x", 1, "b.exe")
        d.set_slot(self.M, self.L, 0, "Any program")
        self.assertEqual(list(d.data["arrange"]["slots"]), ["OTHER"])
        self.assertFalse(d.set_slot(self.M, self.L, 9, None))  # nothing to clear

    def test_clear_when_no_arrange_section(self):
        d = self.doc()
        del d.data["arrange"]
        d._set_baseline(b"")
        self.assertFalse(d.set_slot(self.M, self.L, 0, None))
        self.assertNotIn("arrange", d.data)
        self.assertEqual(d.get_slots(self.M, self.L), {})
        d.set_slot(self.M, self.L, 0, "a.exe")
        self.assertEqual(d.data["arrange"]["slots"][self.M][self.L], {"0": "a.exe"})

    def test_malformed_sections(self):
        d = self.doc()
        d.data["arrange"]["slots"] = []
        with self.assertRaises(gm.ConfigError):
            d.set_slot(self.M, self.L, 0, "a.exe")
        d.data["arrange"]["slots"] = {self.M: {self.L: {"x": "a.exe", "1": 5, "2": " "}}}
        self.assertEqual(d.get_slots(self.M, self.L), {})
        d.data["arrange"] = 5
        with self.assertRaises(gm.ConfigError):
            d.set_slot(self.M, self.L, 0, "a.exe")

    def test_bad_slot_data_fails_validation(self):
        d = self.doc()
        d.data["arrange"]["slots"] = {self.M: {self.L: {"zero": "a.exe"}}}
        with self.assertRaises(gm.ValidationFailed):
            d.save()

    def test_low_priority_slot(self):
        d = self.doc()
        self.assertFalse(d.set_slot_priority(self.M, self.L, 0, "low"))  # empty tile
        d.set_slot(self.M, self.L, 0, "a.exe")
        self.assertEqual(d.get_slot_priority(self.M, self.L, 0), "normal")
        self.assertTrue(d.set_slot_priority(self.M, self.L, 0, "low"))
        self.assertFalse(d.set_slot_priority(self.M, self.L, 0, "low"))
        zones = d.data["arrange"]["slots"][self.M][self.L]
        self.assertEqual(zones, {"0": {"program": "a.exe", "priority": "low"}})
        self.assertEqual(d.get_slots(self.M, self.L), {0: "a.exe"})
        self.assertEqual(d.get_low_slots(self.M, self.L), {0})
        self.assertEqual(d.validate(), [])
        # a new program keeps the tile's priority
        self.assertTrue(d.set_slot(self.M, self.L, 0, "b.exe"))
        self.assertEqual(zones["0"], {"program": "b.exe", "priority": "low"})
        self.assertIn("b.exe", d.configured_programs())
        # back to normal is the plain string again
        self.assertTrue(d.set_slot_priority(self.M, self.L, 0, "normal"))
        self.assertEqual(zones["0"], "b.exe")
        # clearing forgets it
        d.set_slot_priority(self.M, self.L, 0, "low")
        d.set_slot(self.M, self.L, 0, None)
        d.set_slot(self.M, self.L, 0, "c.exe")
        self.assertEqual(d.get_slot_priority(self.M, self.L, 0), "normal")
        with self.assertRaises(ValueError):
            d.set_slot_priority(self.M, self.L, 0, "high")

    def test_move_slot(self):
        d = self.doc()
        a, b, c = (self.M, self.L, 0), (self.M, self.L, 1), ("OTHER", "x", 2)
        self.assertFalse(d.move_slot(a, b))  # nothing to drag
        d.set_slot(*a, "a.exe")
        d.set_slot_priority(*a, "low")
        d.set_slot(*b, "b.exe")
        self.assertFalse(d.move_slot(a, a))
        # swap keeps each program's priority
        self.assertTrue(d.move_slot(a, b))
        self.assertEqual(d.data["arrange"]["slots"][self.M][self.L],
                         {"0": "b.exe", "1": {"program": "a.exe", "priority": "low"}})
        # onto an empty tile (another monitor): a move, the source empties
        self.assertTrue(d.move_slot(b, c))
        self.assertEqual(d.get_slots(self.M, self.L), {0: "b.exe"})
        self.assertEqual(d.get_slot(*c), "a.exe")
        self.assertEqual(d.get_slot_priority(*c), "low")
        # copy leaves the source alone
        self.assertTrue(d.move_slot(a, b, copy=True))
        self.assertEqual(d.get_slots(self.M, self.L), {0: "b.exe", 1: "b.exe"})
        self.assertFalse(d.move_slot(a, b, copy=True))  # already the same
        self.assertFalse(d.move_slot(a, b))  # swapping equal entries changes nothing
        self.assertEqual(d.validate(), [])
        # per preset
        d.create_preset("Coding")
        d.set_slot(*a, "p.exe", "Coding")
        self.assertTrue(d.move_slot(a, b, "Coding"))
        self.assertEqual(d.get_slots(self.M, self.L, "Coding"), {1: "p.exe"})
        self.assertEqual(d.get_slots(self.M, self.L), {0: "b.exe", 1: "b.exe"})

    def test_bad_slot_priority_fails_validation(self):
        d = self.doc()
        d.data["arrange"]["slots"] = {self.M: {self.L: {"0": {"program": "a.exe", "priority": "x"}}}}
        self.assertTrue(any("priority" in p for p in d.validate()))
        d.data["arrange"]["slots"] = {self.M: {self.L: {"0": {"priority": "low"}}}}
        self.assertTrue(any("file name" in p for p in d.validate()))

    def test_configured_programs(self):
        d = self.doc()
        d.set_slot(self.M, self.L, 0, "slot.exe")
        self.assertEqual(sorted(d.configured_programs()), ["slot.exe", "x.exe"])

    def test_edit_flow_dirty_and_revert(self):
        d = self.doc()
        d.set_slot(self.M, self.L, 2, "a.exe")
        self.assertTrue(d.dirty)
        d.revert()
        self.assertFalse(d.dirty)
        self.assertNotIn("slots", d.data["arrange"])

    def test_conflict_flow_for_slots(self):
        d = self.doc()
        d.set_slot(self.M, self.L, 2, "a.exe")
        other = dict(SAMPLE)
        other["fps"] = 12
        self.write(other)
        with self.assertRaises(gm.ConflictError):
            d.save()

    def test_presets_crud_slots_and_key_references(self):
        d = self.doc()
        self.assertEqual(d.list_presets(), ["Default"])
        d.set_slot(self.M, self.L, 0, "default.exe")
        self.assertEqual(d.create_preset("Coding", copy_from="Default"), "Coding")
        self.assertEqual(d.list_presets(), ["Default", "Coding"])
        self.assertEqual(d.get_slot(self.M, self.L, 0, "Coding"), "default.exe")
        d.set_slot(self.M, self.L, 0, "coding.exe", "Coding")
        self.assertEqual(d.get_slot(self.M, self.L, 0, "Default"), "default.exe")
        self.assertEqual(d.get_slot(self.M, self.L, 0, "Coding"), "coding.exe")
        # clearing the last slot of a named preset keeps the preset itself
        self.assertTrue(d.set_slot(self.M, self.L, 0, None, "Coding"))
        self.assertIn("Coding", d.data["arrange"]["presets"])
        self.assertEqual(d.get_slots(self.M, self.L, "Coding"), {})

        # monitor layout override in a preset
        self.assertTrue(d.set_preset_layout(self.M, "{other}", "Coding"))
        self.assertEqual(d.get_preset_layout(self.M, "Coding"), "{other}")
        self.assertIn("coding.exe", d.configured_programs() + ["coding.exe"])

        # action referencing preset, rename updates action, delete resets action
        d.set_action("G2", None, {"type": "arrange", "preset": "Coding"})
        self.assertEqual(gm.action_summary(d.get_action("G2")), "tidy (Coding)")
        self.assertEqual(d.preset_users("Coding"), ["G2"])
        self.assertEqual(d.validate(), [])

        self.assertEqual(d.rename_preset("Coding", "Work"), "Work")
        self.assertEqual(d.get_action("G2"), {"type": "arrange", "preset": "Work"})
        self.assertEqual(d.get_preset_layout(self.M, "Work"), "{other}")

        with self.assertRaises(ValueError):
            d.create_preset("default")
        with self.assertRaises(ValueError):
            d.create_preset("WORK")

        self.assertTrue(d.delete_preset("Work", reset_keys=True))
        self.assertEqual(d.list_presets(), ["Default"])
        self.assertEqual(d.get_action("G2"), {"type": "arrange"})
        self.assertNotIn("presets", d.data["arrange"])
        self.assertEqual(d.validate(), [])

        # cannot delete the default layout when it is the only profile
        self.assertFalse(d.delete_preset("Default"))

        # rename the default layout, reuse "Default" as a named preset, then delete the main one
        self.assertEqual(d.rename_preset("Default", "Main"), "Main")
        self.assertEqual(d.list_presets(), ["Main"])
        self.assertEqual(d.get_slot(self.M, self.L, 0, "Main"), "default.exe")
        self.assertEqual(gm.action_summary(d.get_action("G2"), d.default_preset_name()), "tidy (Main)")
        self.assertEqual(d.preset_users("Main"), ["G1", "G2"])
        self.assertEqual(d.validate(), [])

        # cannot collide with the renamed default layout, but "Default" is now free
        with self.assertRaises(ValueError):
            d.create_preset("main")
        self.assertEqual(d.create_preset("Default"), "Default")
        d.set_slot(self.M, self.L, 1, "reused.exe", "Default")
        d.set_action("G3", None, {"type": "arrange", "preset": "Default"})
        self.assertEqual(d.get_action("G3"), {"type": "arrange", "preset": "Default"})
        self.assertEqual(d.validate(), [])

        # deleting the main layout promotes the next profile and keeps keys working
        self.assertTrue(d.delete_preset("Main", reset_keys=True))
        self.assertEqual(d.list_presets(), ["Default"])
        self.assertEqual(d.get_slot(self.M, self.L, 1, "Default"), "reused.exe")
        self.assertIsNone(d.get_slot(self.M, self.L, 0, "Default"))
        self.assertEqual(d.get_action("G3"), {"type": "arrange"})
        self.assertEqual(d.validate(), [])
        self.assertFalse(d.delete_preset("Default"))


class GeometryTests(unittest.TestCase):
    def test_fit_two_monitors_negative_coordinates(self):
        rects = [(-1920, 0, 0, 1080), (0, 0, 2560, 1440)]
        tf = gm.fit_transform(rects, 900, 400, pad=10)
        self.assertAlmostEqual(tf[0], min(880 / 4480, 380 / 1440))
        left = gm.to_canvas(rects[0], tf)
        right = gm.to_canvas(rects[1], tf)
        self.assertAlmostEqual(left[2], right[0])  # touching monitors still touch
        self.assertGreaterEqual(left[0], 10 - 1e-6)
        self.assertLessEqual(right[2], 890 + 1e-6)
        self.assertLessEqual(right[3], 390 + 1e-6)

    def test_proportions_kept(self):
        for rect in ((0, 0, 2560, 1440), (0, 0, 1440, 2560), (-3000, -500, -1000, 1500)):
            tf = gm.fit_transform([rect], 700, 500, pad=12)
            x1, y1, x2, y2 = gm.to_canvas(rect, tf)
            self.assertAlmostEqual((x2 - x1) / (y2 - y1),
                                   (rect[2] - rect[0]) / (rect[3] - rect[1]))
            self.assertGreaterEqual(x1, 12 - 1e-6)
            self.assertLessEqual(x2, 688 + 1e-6)
            self.assertGreaterEqual(y1, 12 - 1e-6)
            self.assertLessEqual(y2, 488 + 1e-6)

    def test_portrait_next_to_landscape_is_centered(self):
        rects = [(0, 0, 2560, 1440), (2560, -300, 4000, 2260)]
        tf = gm.fit_transform(rects, 800, 600, pad=0)
        top = min(gm.to_canvas(r, tf)[1] for r in rects)
        bottom = max(gm.to_canvas(r, tf)[3] for r in rects)
        self.assertAlmostEqual(top, 600 - bottom)  # vertically centered
        self.assertAlmostEqual(bottom - top, 2560 * tf[0])

    def test_degenerate_input(self):
        self.assertEqual(gm.fit_transform([], 100, 100), (1.0, 0.0, 0.0))
        self.assertEqual(gm.fit_transform([(0, 0, 10, 10)], 10, 10, pad=12), (1.0, 0.0, 0.0))
        s, _, _ = gm.fit_transform([(5, 5, 5, 5)], 100, 100)  # zero-size rect
        self.assertGreater(s, 0)

    def test_hit_prefers_smallest_and_handles_edges(self):
        tiles = [("big", (0, 0, 100, 100)), ("small", (20, 20, 40, 40)),
                 ("far", (200, 0, 300, 50))]
        self.assertEqual(gm.hit_tile(tiles, 30, 30), "small")
        self.assertEqual(gm.hit_tile(tiles, 60, 60), "big")
        self.assertEqual(gm.hit_tile(tiles, 250, 25), "far")
        self.assertIsNone(gm.hit_tile(tiles, 150, 25))
        self.assertEqual(gm.hit_tile(tiles, 0, 0), "big")  # edges count
        self.assertEqual(gm.hit_tile([("a", (0, 0, 10, 10)), ("b", (0, 0, 10, 10))], 5, 5), "b")
        self.assertIsNone(gm.hit_tile([], 1, 1))

    def test_neighbors(self):
        tiles = [("a", (0, 0, 100, 100)), ("b", (100, 0, 200, 100)), ("c", (0, 100, 100, 200)),
                 ("d", (100, 100, 200, 200))]
        self.assertEqual(gm.neighbor_tile(tiles, "a", "right"), "b")
        self.assertEqual(gm.neighbor_tile(tiles, "a", "down"), "c")
        self.assertEqual(gm.neighbor_tile(tiles, "d", "left"), "c")
        self.assertEqual(gm.neighbor_tile(tiles, "d", "up"), "b")
        self.assertEqual(gm.neighbor_tile(tiles, "a", "left"), "a")
        self.assertEqual(gm.neighbor_tile(tiles, "zzz", "left"), "a")
        self.assertIsNone(gm.neighbor_tile([], "a", "left"))

    def test_fit_text(self):
        self.assertEqual(gm.fit_text("Code - Insiders.exe", 30), "Code - Insiders.exe")
        self.assertEqual(gm.fit_text("Code - Insiders.exe", 8), "Code - \u2026")
        self.assertEqual(gm.fit_text("abc", 1), "a")
        self.assertEqual(gm.fit_text("abc", 0), "")
        self.assertEqual(gm.fit_text("abc", -3), "")

    def test_view_zoom_and_pan(self):
        rects = [(-1920, 0, 0, 1080), (0, 0, 2560, 1440)]
        self.assertEqual(gm.view_transform(rects, 900, 400, 12.0), gm.fit_transform(rects, 900, 400, 12.0))
        # zooming around (cx, cy) keeps the world point under the cursor fixed
        cx, cy = 220.0, 160.0
        tf0 = gm.view_transform(rects, 900, 400, 12.0, 1.0, (0.0, 0.0))
        wx = (cx - tf0[1]) / tf0[0]
        wy = (cy - tf0[2]) / tf0[0]
        zoom, pan = gm.zoom_at(rects, 900, 400, 12.0, 1.0, (0.0, 0.0), cx, cy, 2.5)
        self.assertAlmostEqual(zoom, 2.5)
        tf1 = gm.view_transform(rects, 900, 400, 12.0, zoom, pan)
        self.assertAlmostEqual(wx * tf1[0] + tf1[1], cx, places=5)
        self.assertAlmostEqual(wy * tf1[0] + tf1[2], cy, places=5)
        # dragging right moves the canvas image right and stays clamped to the layout
        pan2 = gm.pan_by(rects, 900, 400, 12.0, zoom, pan, 60.0, 0.0)
        tf2 = gm.view_transform(rects, 900, 400, 12.0, zoom, pan2)
        self.assertGreater(tf2[1], tf1[1])
        pan_far = gm.pan_by(rects, 900, 400, 12.0, zoom, pan, 1e6, 1e6)
        self.assertEqual(pan_far, gm.clamp_pan(rects, 900, 400, 12.0, zoom, (-1e6, -1e6)))
        # zooming back out resets pan to origin and clamps at 1.0
        zoom_out, pan_out = gm.zoom_at(rects, 900, 400, 12.0, zoom, pan2, cx, cy, 0.1)
        self.assertEqual((zoom_out, pan_out), (1.0, (0.0, 0.0)))
        # max zoom clamp
        zoom_hi, _ = gm.zoom_at(rects, 900, 400, 12.0, 8.0, (0.0, 0.0), cx, cy, 10.0, max_zoom=16.0)
        self.assertEqual(zoom_hi, 16.0)


class SnapshotTests(unittest.TestCase):
    GOOD = {"monitors": [{"name": "DEL4080", "title": "DELL", "rect": [-1920, 0, 0, 1080],
                          "work": [-1920, 0, 0, 1040], "layout": "Grid", "layout_id": "{a}",
                          "zones": [[-1920, 0, -960, 1040]], "managed": True, "ignored": False}],
            "programs": ["a.exe", "", 5, "b.exe"]}

    def test_parse_good(self):
        s = gm.parse_snapshot(self.GOOD)
        self.assertEqual(s.programs, ["a.exe", "b.exe"])
        self.assertEqual(s.monitors[0]["zones"], [[-1920.0, 0.0, -960.0, 1040.0]])
        self.assertTrue(gm.monitor_editable(s.monitors[0]))
        self.assertEqual(gm.resolve_monitor_layout(s.monitors[0], None)[1], "{a}")

    def test_layout_options_override(self):
        raw = {
            "monitors": [{
                **self.GOOD["monitors"][0],
                "layout_options": [{"id": "{b}", "name": "Alt", "zones": [[-1920, 0, 0, 1040]]}],
            }],
            "programs": [],
        }
        s = gm.parse_snapshot(raw)
        self.assertEqual(gm.resolve_monitor_layout(s.monitors[0], "{b}"),
                         ("Alt", "{b}", [[-1920.0, 0.0, 0.0, 1040.0]]))
        self.assertEqual(gm.resolve_monitor_layout(s.monitors[0], "{missing}")[1], "{a}")

    def test_editable_rules(self):
        base = gm.parse_snapshot(self.GOOD).monitors[0]
        for change in ({"ignored": True}, {"managed": False}, {"layout_id": ""}, {"zones": []}):
            self.assertFalse(gm.monitor_editable({**base, **change}), change)

    def test_parse_defaults_and_bad(self):
        m = {"name": "X", "rect": [0, 0, 10, 10]}
        s = gm.parse_snapshot({"monitors": [m]})
        self.assertEqual((s.monitors[0]["zones"], s.monitors[0]["title"]), ([], "X"))
        for bad in (None, [], {"monitors": 5}, {"monitors": [5]}, {"monitors": [{"rect": []}]},
                    {"monitors": [{"name": "X", "rect": [1, 2, 3]}]},
                    {"monitors": [{"name": "X", "rect": [0, 0, 1, 1], "zones": [[1, 2]]}]}):
            with self.assertRaises(ValueError, msg=bad):
                gm.parse_snapshot(bad)

    def test_fetch_wraps_everything(self):
        self.assertTrue(gm.fetch_snapshot(lambda cfg: self.GOOD, {}).ok)
        for exc in (OSError("fancyzones files missing"), ValueError("corrupt"),
                    KeyError("applied-layouts"), RuntimeError("boom"), ImportError("x")):
            def provider(cfg, exc=exc):
                raise exc
            r = gm.fetch_snapshot(provider, {})
            self.assertFalse(r.ok)
            self.assertIn(type(exc).__name__, r.error)
        self.assertFalse(gm.fetch_snapshot(lambda cfg: "junk", {}).ok)
        seen = []
        gm.fetch_snapshot(lambda cfg: seen.append(cfg) or self.GOOD, None)
        self.assertEqual(seen, [{}])


class ArrangeClientTests(unittest.TestCase):
    def test_arrange_requests(self):
        srv = FakeDaemon()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        srv.reply[("POST", "/arrange")] = (200, {"actions": ["a -> zone 1"], "moves": 1,
                                                 "windows": 3, "overlapping": 0})
        c = gm.DaemonClient("127.0.0.1", srv.port, timeout=0.2)
        self.assertEqual(c.arrange(True).data["actions"], ["a -> zone 1"])
        self.assertTrue(c.arrange().ok)
        self.assertTrue(c.arrange(False, preset="Coding").ok)
        self.assertTrue(c.arrange(True, preset="Default").ok)
        self.assertEqual(srv.requests[0][2], {"dry_run": True})
        self.assertEqual(srv.requests[1][2], {})
        self.assertEqual(srv.requests[2][2], {"preset": "Coding"})
        self.assertEqual(srv.requests[3][2], {"dry_run": True})
        self.assertNotIn("Origin", srv.requests[0][3])


class UndoTests(TempConfig):
    def test_steps_back_through_saves(self):
        d = self.doc()
        self.assertFalse(d.can_undo)
        self.assertFalse(d.undo())
        for label in ("one", "two"):
            d.update_key("G1", label=label)
            d.save()
        self.assertTrue(d.undo())
        d.save(record=False)
        self.assertEqual(self.read()["keys"]["G1"]["label"], "one")
        self.assertTrue(d.undo())
        d.save(record=False)
        self.assertEqual(self.read(), SAMPLE)
        self.assertFalse(d.can_undo)

    def test_unsaved_edits_go_first(self):
        d = self.doc()
        d.update_key("G1", label="saved")
        d.save()
        d.update_key("G1", label="not yet")
        self.assertTrue(d.undo())
        self.assertFalse(d.dirty)
        self.assertEqual(d.get_key("G1")["label"], "saved")
        self.assertTrue(d.can_undo)

    def test_rereading_the_file_forgets_history(self):
        d = self.doc()
        d.update_key("G1", label="x")
        d.save()
        d.revert()
        self.assertFalse(d.can_undo)

    def test_history_is_limited(self):
        d = self.doc()
        for i in range(gm.UNDO_STEPS + 5):
            d.update_key("G1", label=f"n{i}")
            d.save()
        self.assertEqual(len(d._history), gm.UNDO_STEPS)


class SwapTests(TempConfig):
    def test_everything_moves_including_unknown_fields_and_the_tidy_led(self):
        d = self.doc()
        one, ten = d.get_key("G1"), d.get_key("G10")
        self.assertTrue(d.swap_keys("G1", "G10"))
        self.assertEqual(d.get_key("G1"), ten)
        self.assertEqual(d.get_key("G10"), one)
        self.assertEqual(d.data["arrange"]["led_key"], "G10")
        self.assertEqual(d.validate(), [])
        d.swap_keys("G10", "G1")
        self.assertFalse(d.dirty)

    def test_onto_a_key_with_no_settings(self):
        d = self.doc()
        ten = d.get_key("G10")
        self.assertTrue(d.swap_keys("G10", "G3"))
        self.assertEqual(list(d.data["keys"]), ["G1", "G3"])
        self.assertEqual(d.get_key("G3"), ten)
        self.assertEqual(d.data["arrange"]["led_key"], "G1")

    def test_nothing_to_do(self):
        d = self.doc()
        self.assertFalse(d.swap_keys("G1", "G1"))
        self.assertFalse(d.swap_keys("G2", "G3"))
        self.assertFalse(d.dirty)
        with self.assertRaises(KeyError):
            d.swap_keys("G1", "G19")


class SnapActionTests(TempConfig):
    def test_every_direction_is_valid_and_kept(self):
        d = self.doc()
        for direction in ("left", "right", "up", "down"):
            action = {"type": "snap", "direction": direction}
            d.set_action("G2", None, action)
            self.assertEqual(d.get_action("G2"), action)
            self.assertEqual(d.validate(), [])
            self.assertEqual(gm.action_summary(action), f"snap {direction}")
            self.assertIn(direction, gm.SNAP_LABELS)

    def test_direction_is_required(self):
        d = self.doc()
        for action in ({"type": "snap"}, {"type": "snap", "direction": "north"}):
            d.set_action("G2", None, action)
            self.assertTrue(any(p.startswith("G2:") for p in d.validate()), action)


class PowerToysAndAdminTests(TempConfig):
    def test_powertoys_actions_validate_and_summarize(self):
        d = self.doc()
        for tid, label, _kind, _target in gm.POWERTOYS_TOOLS:
            action = {"type": "powertoys", "tool": tid}
            d.set_action("G2", None, action)
            self.assertEqual(d.get_action("G2"), action)
            self.assertEqual(d.validate(), [])
            self.assertEqual(gm.action_summary(action), label)
        for bad in ({"type": "powertoys"}, {"type": "powertoys", "tool": "nope"}):
            d.set_action("G2", None, bad)
            self.assertTrue(any(p.startswith("G2:") for p in d.validate()), bad)

    def test_run_as_admin_setting_and_health(self):
        d = self.doc()
        self.assertFalse(d.get_setting("run_as_admin"))
        self.assertTrue(d.set_setting("run_as_admin", True))
        self.assertEqual(d.validate(), [])
        d.data["run_as_admin"] = "yes"
        self.assertTrue(any("run_as_admin" in p for p in d.validate()))
        level, text = gm.describe_health(
            gm.Reply(True, 200, {"connected": True, "device": "K95",
                                 "macro_keys": True, "elevated": True}))
        self.assertEqual(level, "ok")
        self.assertIn("(admin)", text)


class RealConfigIsReadOnlyHere(unittest.TestCase):
    def test_real_config_loads_and_formats_without_writing(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        if not os.path.exists(path):
            self.skipTest("no config.json")
        before = rb(path)
        try:
            d = gm.ConfigDoc.load(path)
        except gm.ConfigError:
            self.skipTest("config.json is being edited")
        self.assertEqual(json.loads(gm.dumps(d.data)), d.data)
        self.assertEqual(rb(path), before)


if __name__ == "__main__":
    unittest.main()
