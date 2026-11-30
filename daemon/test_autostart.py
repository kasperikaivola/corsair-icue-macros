"""Tests for autostart, app_paths and the daemon's quit handling.

The registry tests use a throwaway key under HKCU, never the real Run key.
Run from this folder:  .venv\\Scripts\\python -m unittest test_autostart
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
import uuid
import winreg
from pathlib import Path
from unittest import mock

import app_paths
import autostart

ROOT = rf"Software\gkeys-test-{uuid.uuid4().hex}"


class AutostartTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self._remove_keys)
        self.a = autostart.Autostart('"C:\\x y\\gkeys-daemon.exe"', ROOT + r"\Run",
                                     ROOT + r"\Approved", "GKeyLights")

    def _remove_keys(self):
        for key in (ROOT + r"\Run", ROOT + r"\Approved", ROOT):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except FileNotFoundError:
                pass

    def _disable_in_task_manager(self, first_byte: int):
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.a.approved_key, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, self.a.name, 0, winreg.REG_BINARY,
                              bytes([first_byte]) + bytes(11))

    def test_missing_keys_mean_off(self):
        self.assertFalse(self.a.is_enabled())
        self.a.set(False)  # nothing to delete is fine
        self.assertFalse(self.a.is_enabled())

    def test_on_writes_the_command_and_off_removes_it(self):
        self.a.set(True)
        self.assertTrue(self.a.is_enabled())
        self.assertEqual(autostart._read(self.a.run_key, self.a.name), self.a.command)
        self.a.set(False)
        self.assertFalse(self.a.is_enabled())
        self.assertIsNone(autostart._read(self.a.run_key, self.a.name))

    def test_task_manager_disabled_reads_as_off_and_on_clears_it(self):
        self.a.set(True)
        self._disable_in_task_manager(3)
        self.assertFalse(self.a.is_enabled())
        self.a.set(True)
        self.assertTrue(self.a.is_enabled())

    def test_task_manager_enabled_flag_reads_as_on(self):
        self.a.set(True)
        self._disable_in_task_manager(2)
        self.assertTrue(self.a.is_enabled())

    def test_too_long_command_is_refused_and_nothing_written(self):
        long = autostart.Autostart("x" * 261, self.a.run_key, self.a.approved_key, self.a.name)
        with self.assertRaises(OSError):
            long.set(True)
        self.assertFalse(long.is_enabled())


class PathTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="gk paths "))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.default = self.dir / "default.json"
        self.default.write_text('{"a": 1}', encoding="utf-8")

    def test_seed_creates_once_and_never_overwrites(self):
        path = self.dir / "new folder" / "config.json"
        app_paths.seed_config(path, self.default)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"a": 1}')
        path.write_text('{"mine": true}', encoding="utf-8")
        app_paths.seed_config(path, self.default)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"mine": true}')
        self.assertEqual([p.name for p in path.parent.iterdir()], ["config.json"])

    def test_from_source_the_files_stay_next_to_the_code(self):
        self.assertEqual(app_paths.config_path(), app_paths.HERE / "config.json")
        command = app_paths.daemon_command()
        self.assertIn("pythonw.exe", command)
        self.assertIn(f'"{app_paths.HERE / "gkeys_daemon.py"}"', command)

    def test_installed_uses_the_user_profile_and_the_daemon_exe(self):
        meipass = self.dir / "_internal"
        (meipass / "defaults").mkdir(parents=True)
        shutil.copy(self.default, meipass / "defaults" / "config.json")
        env = {"APPDATA": str(self.dir / "roaming"), "LOCALAPPDATA": str(self.dir / "local")}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(app_paths, "FROZEN", True), \
                mock.patch("sys._MEIPASS", str(meipass), create=True), \
                mock.patch("sys.executable", str(self.dir / "app" / "gkeys-gui.exe")):
            config = app_paths.config_path()
            self.assertEqual(config, self.dir / "roaming" / "G-Key Lights" / "config.json")
            self.assertTrue(config.exists())
            self.assertEqual(app_paths.log_path(),
                             self.dir / "local" / "G-Key Lights" / "gkeys.log")
            self.assertEqual(app_paths.daemon_command(),
                             f'"{self.dir / "app" / "gkeys-daemon.exe"}"')


class QuitTests(unittest.TestCase):
    """The daemon's /quit, --stop and one-daemon-per-port, without any SDK work."""

    def setUp(self):
        import gkeys_daemon
        self.d = gkeys_daemon
        app = mock.Mock()
        self.server = self.d.Server(("127.0.0.1", 0), self.d.make_handler(app))
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_address[1]
        self.dir = Path(tempfile.mkdtemp(prefix="gk quit "))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.config = self.dir / "config.json"
        self.config.write_text(f'{{"host": "127.0.0.1", "port": {self.port}}}', encoding="utf-8")

    def _serve(self):
        import threading

        def run():
            self.server.serve_forever(poll_interval=0.05)
            self.server.server_close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_a_second_daemon_cannot_take_the_port(self):
        with self.assertRaises(OSError):
            self.d.Server(("127.0.0.1", self.port), self.d.make_handler(mock.Mock()))

    def test_stop_ends_the_server(self):
        thread = self._serve()
        self.assertTrue(self.d.stop_running(self.config))
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_stop_with_nothing_running_succeeds(self):
        self.server.server_close()
        self.assertTrue(self.d.stop_running(self.config))

    def test_a_web_page_cannot_quit_the_daemon(self):
        import urllib.error
        import urllib.request
        self._serve()
        self.addCleanup(self.server.shutdown)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/quit", data=b"{}",
                                     headers={"Origin": "https://example.com"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        self.assertEqual(e.exception.code, 403)
        e.exception.close()


if __name__ == "__main__":
    unittest.main()
