"""Unit tests for PortStat's non-GUI logic. Run with: python -m unittest -v"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil

from src.config import (
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_WIDTH,
    ConfigManager,
    PortProcessInfo,
)
from src.killer import KillResult, protection_reason, stop_entry
from src.scanner import PortScanner, filter_entries, parse_docker_ports


def make_entry(**overrides: object) -> PortProcessInfo:
    values: dict[str, object] = {
        "port": 3000,
        "pid": 1234,
        "name": "node.exe",
        "command_summary": "vite --port 3000",
        "raw_cmdline": ["node.exe", "vite"],
        "cwd": r"C:\work\shop-frontend",
        "memory_mb": 50.0,
        "uptime_str": "5m",
        "is_dev_port": True,
    }
    values.update(overrides)
    return PortProcessInfo(**values)  # type: ignore[arg-type]


class DockerParsingTests(unittest.TestCase):
    def test_parses_ipv4_ipv6_and_ranges(self) -> None:
        output = (
            "db\t0.0.0.0:5432->5432/tcp, [::]:5432->5432/tcp\n"
            "api\t0.0.0.0:8000-8002->8000-8002/tcp\n"
            "internal\t6379/tcp\n"
        )
        ports = parse_docker_ports(output)
        self.assertEqual(ports[5432], "db")
        self.assertEqual([ports[p] for p in (8000, 8001, 8002)], ["api"] * 3)
        self.assertNotIn(6379, ports)

    def test_ignores_malformed_lines(self) -> None:
        self.assertEqual(parse_docker_ports("garbage\n\n"), {})


class FilterTests(unittest.TestCase):
    def test_matches_port_name_cwd_and_container(self) -> None:
        entries = [
            make_entry(),
            make_entry(port=5432, name="com.docker.backend.exe", docker_container="pg", cwd=""),
        ]
        self.assertEqual(len(filter_entries(entries, "")), 2)
        self.assertEqual(filter_entries(entries, "shop")[0].port, 3000)
        self.assertEqual(filter_entries(entries, "PG")[0].port, 5432)
        self.assertEqual(filter_entries(entries, "5432")[0].port, 5432)
        self.assertEqual(filter_entries(entries, "nomatch"), [])


class SummarizeTests(unittest.TestCase):
    def test_shortens_paths_and_truncates(self) -> None:
        summary = PortScanner._summarize_cmdline(
            "python.exe", ["python.exe", r"C:\a\b\c\manage.py", "runserver"]
        )
        self.assertEqual(summary, "c/manage.py runserver")
        long = PortScanner._summarize_cmdline("x", ["x", "y" * 100])
        self.assertTrue(long.endswith("...") and len(long) == 71)
        self.assertEqual(PortScanner._summarize_cmdline("x.exe", []), "x.exe")


class ScannerForwarderTests(unittest.TestCase):
    """A port published by Docker is listened on by both forwarder processes."""

    @staticmethod
    def _fake_process(pid: int) -> mock.MagicMock:
        names = {21556: "com.docker.backend.exe", 23540: "wslrelay.exe"}
        proc = mock.MagicMock()
        proc.name.return_value = names[pid]
        proc.cmdline.return_value = [names[pid], "--mode", "1"]
        proc.cwd.return_value = ""
        proc.memory_info.return_value = SimpleNamespace(rss=4 * 1024 * 1024)
        proc.create_time.return_value = time.time() - 120
        return proc

    def test_both_forwarders_are_labelled_with_the_container(self) -> None:
        listen = [
            SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8000), pid=pid)
            for pid in (21556, 23540)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            scanner = PortScanner(ConfigManager(Path(tmp) / "config.json"))
            with mock.patch("src.scanner.psutil.net_connections", return_value=listen), mock.patch(
                "src.scanner.psutil.Process", side_effect=self._fake_process
            ), mock.patch.object(scanner, "_get_docker_port_map", return_value={8000: "portainer"}):
                entries = scanner.scan(dev_only_override=False)
        self.assertEqual(len(entries), 2)
        self.assertEqual({e.docker_container for e in entries}, {"portainer"})


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "config.json"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_creates_defaults_when_missing(self) -> None:
        cfg = ConfigManager(self.path).config
        self.assertTrue(self.path.exists())
        self.assertEqual(cfg.window_width, DEFAULT_WINDOW_WIDTH)

    def test_non_object_json_falls_back_and_backs_up(self) -> None:
        self.path.write_text("[]", encoding="utf-8")
        cfg = ConfigManager(self.path).config
        self.assertEqual(cfg.pinned_ports, [])
        self.assertTrue((self.path.parent / "config.corrupt.json").exists())

    def test_clamps_values(self) -> None:
        self.path.write_text(
            json.dumps({"window_width": 10, "poll_interval_sec": 0.1, "pinned_ports": [80, 99999, 80]}),
            encoding="utf-8",
        )
        cfg = ConfigManager(self.path).config
        self.assertEqual(cfg.window_width, MIN_WINDOW_WIDTH)
        self.assertEqual(cfg.poll_interval_sec, 1.0)
        self.assertEqual(cfg.pinned_ports, [80])

    def test_toggle_pin_persists(self) -> None:
        manager = ConfigManager(self.path)
        self.assertTrue(manager.toggle_pin(4000))
        self.assertIn(4000, json.loads(self.path.read_text(encoding="utf-8"))["pinned_ports"])
        self.assertFalse(manager.toggle_pin(4000))


class SafetyTests(unittest.TestCase):
    def test_refuses_own_process_and_ancestors(self) -> None:
        me = psutil.Process(os.getpid())
        self.assertIsNotNone(protection_reason(me))
        parent = me.parent()
        if parent is not None:
            self.assertIsNotNone(protection_reason(parent))

    def test_docker_proxy_without_container_is_not_killed(self) -> None:
        entry = make_entry(name="com.docker.backend.exe", docker_container="")
        result = stop_entry(entry)
        self.assertIsInstance(result, KillResult)
        self.assertFalse(result.success)
        self.assertIn("forwarded by", result.message)


if __name__ == "__main__":
    unittest.main()
