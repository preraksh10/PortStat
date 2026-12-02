"""Tests for supervisor detection and stop routing in ``src.killer``.

Process trees are simulated with fake objects, so no real process is touched.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

import psutil

from src import killer
from src.config import PortProcessInfo
from src.killer import KillResult, _is_supervisor_of, find_server_root, stop_entry


class FakeProc:
    """Minimal stand-in for ``psutil.Process`` used by the killer helpers."""

    def __init__(
        self,
        pid: int,
        name: str,
        cmdline: list[str],
        parent: FakeProc | None = None,
        exe: str = "",
        cmdline_denied: bool = False,
    ) -> None:
        self.pid = pid
        self._name = name
        self._cmdline = cmdline
        self._parent = parent
        self._exe = exe
        self._cmdline_denied = cmdline_denied

    def name(self) -> str:
        return self._name

    def cmdline(self) -> list[str]:
        if self._cmdline_denied:
            raise psutil.AccessDenied(self.pid)
        return list(self._cmdline)

    def exe(self) -> str:
        return self._exe

    def parent(self) -> FakeProc | None:
        return self._parent


def chain(*specs: tuple[str, list[str]]) -> list[FakeProc]:
    """Build a parent chain; ``specs`` go from the top-most ancestor down."""
    procs: list[FakeProc] = []
    parent: FakeProc | None = None
    for offset, (name, cmdline) in enumerate(specs):
        proc = FakeProc(100 + offset, name, cmdline, parent=parent)
        procs.append(proc)
        parent = proc
    return procs


class FindServerRootTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(killer, "_own_lineage_pids", return_value={1})
        patcher.start()
        self.addCleanup(patcher.stop)

    def root_of(self, listener: FakeProc) -> FakeProc:
        with mock.patch.object(killer.psutil, "Process", return_value=listener):
            return find_server_root(listener.pid)  # type: ignore[return-value]

    def test_plain_server_started_from_shell_is_its_own_root(self) -> None:
        _term, _shell, server = chain(
            ("WindowsTerminal.exe", ["WindowsTerminal.exe"]),
            ("powershell.exe", ["powershell.exe"]),
            ("node.exe", ["node.exe", "server.js"]),
        )
        self.assertIs(self.root_of(server), server)

    def test_uvicorn_reload_climbs_to_reloader(self) -> None:
        _shell, reloader, worker = chain(
            ("cmd.exe", ["cmd.exe"]),
            ("python.exe", ["python.exe", "-m", "uvicorn", "app:app", "--reload"]),
            ("python.exe", ["python.exe", "-c", "from multiprocessing.spawn import spawn_main"]),
        )
        self.assertIs(self.root_of(worker), reloader)

    def test_venv_redirector_with_identical_args_climbs(self) -> None:
        _shell, launcher, server = chain(
            ("powershell.exe", ["powershell.exe"]),
            ("python.exe", [r"C:\p\.venv\Scripts\python.exe", "manage.py", "runserver"]),
            ("python.exe", [r"C:\Python312\python.exe", "manage.py", "runserver"]),
        )
        self.assertIs(self.root_of(server), launcher)

    def test_nodemon_through_cmd_shell_climbs_past_shell(self) -> None:
        _term, nodemon, _shell, server = chain(
            ("WindowsTerminal.exe", ["WindowsTerminal.exe"]),
            ("node.exe", ["node.exe", r"C:\p\node_modules\nodemon\bin\nodemon.js", "server.js"]),
            ("cmd.exe", ["cmd.exe", "/d", "/s", "/c", "node server.js"]),
            ("node.exe", ["node.exe", "server.js"]),
        )
        self.assertIs(self.root_of(server), nodemon)

    def test_shell_without_supervisor_above_stops_at_server(self) -> None:
        _npm, _shell, server = chain(
            ("node.exe", ["node.exe", r"C:\nodejs\npm-cli.js", "run", "dev"]),
            ("cmd.exe", ["cmd.exe", "/c", "vite"]),
            ("node.exe", ["node.exe", "vite.js"]),
        )
        self.assertIs(self.root_of(server), server)

    def test_console_script_launcher_climbs(self) -> None:
        launcher = FakeProc(
            100,
            "uvicorn.exe",
            [r"C:\v\Scripts\uvicorn.exe", "app:app"],
            exe=r"C:\v\Scripts\uvicorn.exe",
        )
        server = FakeProc(
            101,
            "python.exe",
            [r"C:\Python312\python.exe", r"C:\v\Scripts\uvicorn.exe", "app:app"],
            parent=launcher,
        )
        self.assertIs(self.root_of(server), launcher)

    def test_never_climbs_into_ide(self) -> None:
        _ide, server = chain(
            ("Code.exe", ["Code.exe", "--watch"]),
            ("node.exe", ["node.exe", "server.js"]),
        )
        self.assertIs(self.root_of(server), server)

    def test_never_climbs_into_protected_process(self) -> None:
        _svc, server = chain(
            ("svchost.exe", ["svchost.exe", "-k", "--reload"]),
            ("node.exe", ["node.exe", "server.js"]),
        )
        self.assertIs(self.root_of(server), server)

    def test_never_climbs_into_portstat_lineage(self) -> None:
        supervisor, server = chain(
            ("python.exe", ["python.exe", "-m", "uvicorn", "app:app", "--reload"]),
            ("python.exe", ["python.exe", "worker"]),
        )
        with mock.patch.object(killer, "_own_lineage_pids", return_value={supervisor.pid}):
            self.assertIs(self.root_of(server), server)

    def test_climb_is_depth_limited(self) -> None:
        procs = chain(*[("node.exe", ["node.exe", "nodemon", str(i)]) for i in range(8)])
        root = self.root_of(procs[-1])
        self.assertIs(root, procs[-1 - killer.MAX_ASCEND_DEPTH])


class IsSupervisorTests(unittest.TestCase):
    def test_unreadable_parent_cmdline_is_not_a_supervisor(self) -> None:
        parent = FakeProc(1, "python.exe", [], cmdline_denied=True)
        child = FakeProc(2, "python.exe", ["python.exe", "app.py"], parent=parent)
        self.assertFalse(_is_supervisor_of(parent, child))  # type: ignore[arg-type]

    def test_unrelated_parent_is_not_a_supervisor(self) -> None:
        parent = FakeProc(1, "python.exe", ["python.exe", "tool.py"])
        child = FakeProc(2, "python.exe", ["python.exe", "app.py"], parent=parent)
        self.assertFalse(_is_supervisor_of(parent, child))  # type: ignore[arg-type]

    @unittest.skipUnless(os.name == "nt", "Windows paths are case-insensitive")
    def test_launcher_path_match_is_case_insensitive(self) -> None:
        parent = FakeProc(1, "flask.exe", ["flask.exe", "run"], exe=r"C:\V\Scripts\flask.exe")
        child = FakeProc(2, "python.exe", ["python.exe", r"c:\v\scripts\FLASK.exe", "run"])
        self.assertTrue(_is_supervisor_of(parent, child))  # type: ignore[arg-type]


def wsl_entry(**overrides: object) -> PortProcessInfo:
    values: dict[str, object] = {
        "port": 8000,
        "pid": 23540,
        "name": "wslrelay.exe",
        "command_summary": "--mode 1 --vm-id {x} --handle 2588",
        "raw_cmdline": ["wslrelay.exe", "--mode", "1"],
        "cwd": "",
        "memory_mb": 4.0,
        "uptime_str": "1h",
        "is_dev_port": True,
    }
    values.update(overrides)
    return PortProcessInfo(**values)  # type: ignore[arg-type]


class ForwarderStopTests(unittest.TestCase):
    def test_wslrelay_is_never_killed(self) -> None:
        with mock.patch.object(killer, "stop_server") as stop_server:
            result = stop_entry(wsl_entry())
        stop_server.assert_not_called()
        self.assertFalse(result.success)
        self.assertIn("forwarded by wslrelay.exe", result.message)

    def test_legacy_docker_proxy_is_never_killed(self) -> None:
        with mock.patch.object(killer, "stop_server") as stop_server:
            result = stop_entry(wsl_entry(name="com.docker.proxy.exe"))
        stop_server.assert_not_called()
        self.assertFalse(result.success)

    def test_wslrelay_with_container_stops_the_container(self) -> None:
        ok = KillResult(True, "Stopped Docker container portainer.")
        with mock.patch.object(killer, "stop_docker_container", return_value=ok) as stop:
            result = stop_entry(wsl_entry(docker_container="portainer"))
        stop.assert_called_once_with("portainer")
        self.assertTrue(result.success)

    def test_regular_server_goes_through_stop_server(self) -> None:
        ok = KillResult(True, "Stopped.")
        with mock.patch.object(killer, "stop_server", return_value=ok) as stop_server:
            stop_entry(wsl_entry(name="node.exe", pid=4321))
        stop_server.assert_called_once_with(4321)


if __name__ == "__main__":
    unittest.main()
