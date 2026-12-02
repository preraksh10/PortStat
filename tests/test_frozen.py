"""Tests for built-executable detection (Nuitka sets ``__compiled__``, not ``sys.frozen``)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src import config, killer


def fake_nuitka(containing_dir: str, original_argv0: str | None):  # noqa: ANN201
    """Simulate a Nuitka build by defining ``__compiled__`` in ``src.config``."""
    compiled = SimpleNamespace(containing_dir=containing_dir, original_argv0=original_argv0)
    return mock.patch.dict(config.__dict__, {"__compiled__": compiled})


class FrozenDetectionTests(unittest.TestCase):
    def test_source_run_is_not_frozen(self) -> None:
        self.assertNotIn("__compiled__", config.__dict__)
        if not getattr(sys, "frozen", False):
            self.assertFalse(config.is_frozen())
        project_root = Path(config.__file__).resolve().parent.parent
        self.assertEqual(config.get_app_base_dir(), project_root)

    def test_nuitka_build_is_frozen(self) -> None:
        with fake_nuitka(r"D:\Apps\PortStat", r"D:\Apps\PortStat\PortStat.exe"):
            self.assertTrue(config.is_frozen())

    def test_pyinstaller_style_frozen_flag_still_works(self) -> None:
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", str(Path("/apps/PortStat/PortStat.exe"))
        ):
            self.assertTrue(config.is_frozen())
            self.assertEqual(
                config.get_app_base_dir(), Path("/apps/PortStat/PortStat.exe").resolve().parent
            )


class NuitkaPathTests(unittest.TestCase):
    def test_onefile_uses_real_exe_dir_not_temp_unpack_dir(self) -> None:
        temp_exe = str(Path(r"C:\Users\u\AppData\Local\Temp\onefile_123\PortStat.exe"))
        with fake_nuitka(r"D:\Apps\PortStat", "PortStat.exe"), mock.patch.object(
            sys, "executable", temp_exe
        ):
            self.assertEqual(config.get_app_base_dir(), Path(r"D:\Apps\PortStat").resolve())
            self.assertEqual(
                config.get_app_executable(), (Path(r"D:\Apps\PortStat") / "PortStat.exe").resolve()
            )

    @unittest.skipUnless(sys.platform == "win32", "Windows adds the .exe suffix")
    def test_argv0_without_extension_gets_exe_suffix(self) -> None:
        with fake_nuitka(r"D:\Apps\PortStat", "PortStat"):
            self.assertEqual(config.get_app_executable().name, "PortStat.exe")

    def test_standalone_falls_back_to_sys_executable_name(self) -> None:
        exe = str(Path(r"D:\Apps\PortStat.dist\PortStat.exe"))
        with fake_nuitka(r"D:\Apps\PortStat.dist", None), mock.patch.object(
            sys, "executable", exe
        ):
            self.assertEqual(
                config.get_app_executable(),
                (Path(r"D:\Apps\PortStat.dist") / "PortStat.exe").resolve(),
            )


class LinkedLaunchTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows symlink semantics")
    def test_command_alias_symlink_resolves_to_real_exe_dir(self) -> None:
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "Packages" / "PortStat"
            links_dir = Path(tmp) / "Links"
            real_dir.mkdir(parents=True)
            links_dir.mkdir()
            (real_dir / "PortStat.exe").write_bytes(b"")
            try:
                os.symlink(real_dir / "PortStat.exe", links_dir / "portstat.exe")
            except OSError:
                self.skipTest("creating symlinks needs Developer Mode or admin rights")
            with fake_nuitka(str(links_dir), "portstat"):
                self.assertEqual(config.get_app_base_dir(), real_dir.resolve())


class StartupShortcutTests(unittest.TestCase):
    def test_built_exe_shortcut_has_no_module_arguments(self) -> None:
        with fake_nuitka(r"D:\Apps\PortStat", r"D:\Apps\PortStat\PortStat.exe"):
            target, arguments, work_dir = killer._startup_launch_spec()
        self.assertEqual(Path(target), (Path(r"D:\Apps\PortStat") / "PortStat.exe").resolve())
        self.assertEqual(arguments, "")
        self.assertEqual(Path(work_dir), Path(r"D:\Apps\PortStat").resolve())

    def test_source_run_shortcut_launches_module(self) -> None:
        if getattr(sys, "frozen", False):
            self.skipTest("running frozen")
        target, arguments, work_dir = killer._startup_launch_spec()
        self.assertEqual(arguments, "-m src.main")
        self.assertEqual(Path(work_dir), Path(config.__file__).resolve().parent.parent)
        self.assertTrue(Path(target).name.lower().startswith("python"))


if __name__ == "__main__":
    unittest.main()
