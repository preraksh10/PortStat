"""Tests for config parsing, logging, PowerShell quoting and Kill-All targeting."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.config import (
    DEFAULT_IGNORED_EXECUTABLES,
    DEFAULT_POLL_INTERVAL_SEC,
    MAX_POLL_INTERVAL_SEC,
    ConfigManager,
    PortProcessInfo,
    setup_logging,
)
from src.killer import build_shortcut_script, dev_server_targets, entry_key, ps_quote


def make_entry(**overrides: object) -> PortProcessInfo:
    values: dict[str, object] = {
        "port": 3000,
        "pid": 1234,
        "name": "node.exe",
        "command_summary": "vite",
        "raw_cmdline": ["node.exe", "vite"],
        "cwd": "",
        "memory_mb": 1.0,
        "uptime_str": "1m",
        "is_dev_port": True,
    }
    values.update(overrides)
    return PortProcessInfo(**values)  # type: ignore[arg-type]


class ConfigParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "config.json"

    def load(self, data: object) -> ConfigManager:
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertNoLogs("src", level="ERROR"):
            return ConfigManager(self.path)

    def test_string_booleans_are_parsed_not_truthy(self) -> None:
        cfg = self.load({"hide_system_noise": "false", "dev_ports_only": "No"}).config
        self.assertFalse(cfg.hide_system_noise)
        self.assertFalse(cfg.dev_ports_only)

    def test_one_bad_port_keeps_the_rest(self) -> None:
        cfg = self.load({"pinned_ports": [8000, "abc", None, True, "5173", 0, 70000]}).config
        self.assertEqual(cfg.pinned_ports, [5173, 8000])

    def test_bad_field_resets_only_that_field(self) -> None:
        cfg = self.load(
            {"pinned_ports": [4000], "dev_ports_only": "maybe", "window_width": "wide"}
        ).config
        self.assertEqual(cfg.pinned_ports, [4000])
        self.assertTrue(cfg.dev_ports_only)
        self.assertEqual(cfg.window_width, 660)
        self.assertFalse((self.path.parent / "config.corrupt.json").exists())

    def test_wrong_container_types_fall_back(self) -> None:
        cfg = self.load({"pinned_ports": 3000, "ignored_executables": "svchost.exe"}).config
        self.assertEqual(cfg.pinned_ports, [])
        self.assertEqual(cfg.ignored_executables, DEFAULT_IGNORED_EXECUTABLES)

    def test_poll_interval_rejects_non_finite_and_clamps(self) -> None:
        self.path.write_text('{"poll_interval_sec": Infinity}', encoding="utf-8")
        self.assertEqual(ConfigManager(self.path).config.poll_interval_sec, DEFAULT_POLL_INTERVAL_SEC)
        cfg = self.load({"poll_interval_sec": 1e9}).config
        self.assertEqual(cfg.poll_interval_sec, MAX_POLL_INTERVAL_SEC)

    def test_ignored_executables_are_normalized(self) -> None:
        cfg = self.load({"ignored_executables": [" SvcHost.EXE ", 5, ""]}).config
        self.assertEqual(cfg.ignored_executables, ["svchost.exe"])

    def test_empty_file_is_treated_as_missing(self) -> None:
        self.path.write_text("", encoding="utf-8")
        ConfigManager(self.path)
        self.assertFalse((self.path.parent / "config.corrupt.json").exists())
        self.assertIn("pinned_ports", json.loads(self.path.read_text(encoding="utf-8")))

    def test_invalid_json_is_backed_up(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        ConfigManager(self.path)
        self.assertEqual(
            (self.path.parent / "config.corrupt.json").read_text(encoding="utf-8"), "{not json"
        )


class LoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self._saved = (sys.excepthook, __import__("threading").excepthook)

    def tearDown(self) -> None:
        import threading

        sys.excepthook, threading.excepthook = self._saved
        package_logger = logging.getLogger("src")
        for handler in list(package_logger.handlers):
            if isinstance(handler, logging.FileHandler):
                package_logger.removeHandler(handler)
                handler.close()
        self._dir.cleanup()

    def test_writes_log_file_once_per_directory(self) -> None:
        log_dir = Path(self._dir.name)
        path = setup_logging(log_dir)
        self.assertEqual(setup_logging(log_dir), path)
        file_handlers = [
            h for h in logging.getLogger("src").handlers if isinstance(h, logging.FileHandler)
        ]
        self.assertEqual(len(file_handlers), 1)

        logging.getLogger("src.config").warning("hello from test")
        file_handlers[0].flush()
        assert path is not None
        self.assertIn("hello from test", path.read_text(encoding="utf-8"))

    @unittest.skipUnless(sys.platform == "win32", "8.3 short paths are Windows-only")
    def test_short_and_long_path_share_one_handler(self) -> None:
        import ctypes

        long_dir = Path(self._dir.name) / "long directory name"
        long_dir.mkdir()
        buf = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, len(buf))
        if not buf.value or Path(buf.value) == long_dir:
            self.skipTest("8.3 short names are disabled on this volume")
        setup_logging(Path(buf.value))
        setup_logging(long_dir)
        file_handlers = [
            h for h in logging.getLogger("src").handlers if isinstance(h, logging.FileHandler)
        ]
        self.assertEqual(len(file_handlers), 1)

    def test_save_failure_is_logged(self) -> None:
        manager = ConfigManager(Path(self._dir.name) / "config.json")
        manager.config_path = Path(self._dir.name) / "missing-dir" / "config.json"
        with self.assertLogs("src.config", level="ERROR"):
            manager.save()


class PowerShellQuotingTests(unittest.TestCase):
    def test_quote_doubles_single_quotes_only(self) -> None:
        self.assertEqual(ps_quote(r"C:\it's $HOME `n"), r"'C:\it''s $HOME `n'")

    def test_script_has_no_double_quoted_values(self) -> None:
        script = build_shortcut_script(r"C:\S\PortStat.lnk", r"C:\$x\PortStat.exe", "", r"C:\$x")
        self.assertNotIn('"', script)
        self.assertIn(r"$s.TargetPath = 'C:\$x\PortStat.exe';", script)

    @unittest.skipUnless(sys.platform == "win32", "needs Windows PowerShell")
    def test_quoted_value_round_trips_through_powershell(self) -> None:
        tricky = r"C:\Users\o'brien\$env:TEMP\`t; Remove-Item x"
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"Write-Output {ps_quote(tricky)}"],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        self.assertEqual(proc.stdout.rstrip("\r\n"), tricky)


class KillAllTargetTests(unittest.TestCase):
    def test_skips_databases_and_non_dev_ports(self) -> None:
        entries = [
            make_entry(port=3000, pid=1),
            make_entry(port=5432, pid=2, name="postgres.exe"),
            make_entry(port=49669, pid=3, is_dev_port=False),
        ]
        self.assertEqual([e.port for e in dev_server_targets(entries)], [3000])

    def test_each_process_and_container_once(self) -> None:
        entries = [
            make_entry(port=3000, pid=10),
            make_entry(port=3001, pid=10),
            make_entry(port=8000, pid=21, name="com.docker.backend.exe", docker_container="api"),
            make_entry(port=8000, pid=22, name="wslrelay.exe", docker_container="api"),
            make_entry(port=8080, pid=21, name="com.docker.backend.exe", docker_container="web"),
        ]
        targets = dev_server_targets(entries)
        self.assertEqual([entry_key(e) for e in targets], ["pid:10", "docker:api", "docker:web"])

    def test_container_key_differs_from_pid_key(self) -> None:
        self.assertNotEqual(
            entry_key(make_entry(pid=5)), entry_key(make_entry(pid=5, docker_container="5"))
        )


if __name__ == "__main__":
    unittest.main()
