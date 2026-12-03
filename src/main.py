"""Application entry point with CLI flags, single-instance guard, and Ctrl+Alt+P hotkey."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import Final

from src import __version__
from src.config import ConfigManager, setup_logging
from src.killer import entry_key, stop_entry
from src.scanner import PortScanner
from src.tray import TrayController
from src.ui_popup import PortPopupWindow

# Session-local: tray icons and hotkeys are per user session, so each signed-in
# user may run their own instance.
MUTEX_NAME: Final[str] = "Local\\PortStatSingleInstanceMutex_v1"
ACTIVATE_EVENT_NAME: Final[str] = "Local\\PortStatActivateEvent_v1"
ERROR_ALREADY_EXISTS: Final[int] = 183
EVENT_MODIFY_STATE: Final[int] = 0x0002
INFINITE: Final[int] = 0xFFFFFFFF

MOD_ALT: Final[int] = 0x0001
MOD_CONTROL: Final[int] = 0x0002
MOD_NOREPEAT: Final[int] = 0x4000
WM_HOTKEY: Final[int] = 0x0312
WM_QUIT: Final[int] = 0x0012
VK_P: Final[int] = 0x50
HOTKEY_ID: Final[int] = 1

log = logging.getLogger(__name__)


def _kernel32() -> ctypes.WinDLL:
    """Return kernel32 with ``use_last_error`` so GetLastError is reliable."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.wintypes.HANDLE
    k32.CreateMutexW.restype = handle
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.CreateEventW.restype = handle
    k32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        ctypes.wintypes.BOOL,
        ctypes.wintypes.BOOL,
        ctypes.wintypes.LPCWSTR,
    ]
    k32.OpenEventW.restype = handle
    k32.OpenEventW.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.SetEvent.argtypes = [handle]
    k32.CloseHandle.argtypes = [handle]
    k32.WaitForSingleObject.argtypes = [handle, ctypes.wintypes.DWORD]
    k32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
    return k32


class SingleInstanceGuard:
    """Acquires a named mutex to prevent duplicate tray instances."""

    def __init__(self, mutex_name: str = MUTEX_NAME) -> None:
        self._handle: int | None = None
        self.already_running: bool = False

        if sys.platform == "win32":
            kernel32 = _kernel32()
            self._handle = kernel32.CreateMutexW(None, False, mutex_name)
            if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                self.already_running = True

    def release(self) -> None:
        """Release the mutex handle on application exit."""
        if sys.platform == "win32" and self._handle:
            _kernel32().CloseHandle(self._handle)
            self._handle = None


class ActivationListener:
    """Lets a second launch ask the running instance to show its window."""

    def __init__(self, on_activate: Callable[[], None]) -> None:
        self._on_activate = on_activate
        self._handle: int | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        """Create the named event and wait for signals on a daemon thread."""
        if sys.platform != "win32":
            return
        self._handle = _kernel32().CreateEventW(None, False, False, ACTIVATE_EVENT_NAME)
        if not self._handle:
            return
        threading.Thread(target=self._run, name="ActivationListener", daemon=True).start()

    def _run(self) -> None:
        kernel32 = _kernel32()
        while not self._stopping.is_set():
            kernel32.WaitForSingleObject(self._handle, INFINITE)
            if self._stopping.is_set():
                break
            self._on_activate()

    def stop(self) -> None:
        """Wake and end the listener thread, then close the event handle."""
        if sys.platform != "win32" or not self._handle:
            return
        self._stopping.set()
        kernel32 = _kernel32()
        kernel32.SetEvent(self._handle)
        kernel32.CloseHandle(self._handle)
        self._handle = None

    @staticmethod
    def signal_running_instance() -> None:
        """Ask an already-running instance to show its window."""
        if sys.platform != "win32":
            return
        kernel32 = _kernel32()
        handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, ACTIVATE_EVENT_NAME)
        if handle:
            kernel32.SetEvent(handle)
            kernel32.CloseHandle(handle)


class GlobalHotkeyListener:
    """Listens for system-wide Ctrl+Alt+P shortcut on Windows."""

    def __init__(self, on_trigger: Callable[[], None]) -> None:
        self._on_trigger = on_trigger
        self._thread_id: int | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self.registered: bool = False

    def start(self, wait_sec: float = 1.0) -> bool:
        """Start background Win32 message loop for RegisterHotKey.

        Returns:
            bool: ``True`` if the hotkey was registered (``False`` if another
            application already owns Ctrl+Alt+P or the platform is unsupported).
        """
        if sys.platform != "win32":
            return False
        self._thread = threading.Thread(
            target=self._run,
            name="GlobalHotkeyThread",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=wait_sec)
        return self.registered

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()

        self.registered = bool(
            user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_P)
        )
        self._ready.set()
        if not self.registered:
            return

        msg = ctypes.wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self._on_trigger()
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    def stop(self) -> None:
        """Post WM_QUIT to cleanly exit GetMessageW."""
        if sys.platform == "win32" and self._thread_id and self.registered:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            self._thread_id = None


def _run_cli_if_requested(argv: list[str]) -> int | None:
    """Handle non-GUI CLI flags (--kill, --list) when passed."""
    if not argv:
        return None

    parser = argparse.ArgumentParser(
        prog="PortStat",
        description="Inspect or terminate local listening TCP ports.",
    )
    parser.add_argument(
        "--kill",
        type=int,
        metavar="PORT",
        help="Stop the server listening on PORT (Docker containers via docker stop) and exit.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"PortStat {__version__}",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print active listening TCP ports and exit.",
    )
    args = parser.parse_args(argv)

    cfg = ConfigManager()
    scanner = PortScanner(cfg)

    if args.list:
        entries = scanner.scan(dev_only_override=False)
        for item in entries:
            print(f":{item.port:<6} PID {item.pid:<7} {item.name:<22} {item.command_summary}")
        return 0

    if args.kill is not None:
        entries = [
            e for e in scanner.scan(dev_only_override=False) if e.port == args.kill
        ]
        if not entries:
            print(f"No listening process found on port :{args.kill}")
            return 0
        exit_code = 0
        seen: set[str] = set()
        for entry in entries:
            key = entry_key(entry)
            if key in seen:
                continue
            seen.add(key)
            res = stop_entry(entry)
            print(res.message)
            if not res.success:
                exit_code = 1
        return exit_code

    return None


def main() -> int:
    """Bootstrap the PortStat tray application or CLI mode.

    Returns:
        int: Process exit code (``0`` on clean shutdown).
    """
    if sys.version_info < (3, 12):
        print("PortStat requires Python 3.12 or newer.", file=sys.stderr)
        return 1
    setup_logging()
    cli_exit = _run_cli_if_requested(sys.argv[1:])
    if cli_exit is not None:
        return cli_exit

    guard = SingleInstanceGuard()
    if guard.already_running:
        log.info("already running; asking the existing instance to show its window")
        ActivationListener.signal_running_instance()
        guard.release()
        return 0

    config_manager = ConfigManager()
    scanner = PortScanner(config_manager)

    tray_ref: list[TrayController] = []

    def on_ports_changed() -> None:
        if tray_ref:
            tray_ref[0].request_refresh()

    popup = PortPopupWindow(
        scanner=scanner,
        config_manager=config_manager,
        on_ports_changed=on_ports_changed,
        on_quit_app=lambda: popup.post(shutdown),
    )

    # Tray, hotkey, and activation callbacks run on background threads, so they
    # only enqueue work; the Tk thread executes it.
    def on_toggle_popup() -> None:
        popup.post(popup.toggle_popup)

    def on_activate() -> None:
        popup.post(popup.show_popup)

    hotkey = GlobalHotkeyListener(on_trigger=on_toggle_popup)
    activation = ActivationListener(on_activate=on_activate)

    def shutdown() -> None:
        activation.stop()
        hotkey.stop()
        if tray_ref:
            tray_ref[0].stop()
        popup.quit()
        popup.destroy()

    tray = TrayController(
        scanner=scanner,
        config_manager=config_manager,
        on_toggle_popup=on_toggle_popup,
        on_exit=lambda: popup.post(shutdown),
    )
    tray_ref.append(tray)
    tray.start()
    activation.start()
    hotkey_ok = hotkey.start()
    if not hotkey_ok:
        log.warning("Ctrl+Alt+P is registered by another application; global hotkey disabled")
    popup.set_hotkey_available(hotkey_ok)
    log.info("PortStat %s started (PID %s)", __version__, os.getpid())

    try:
        popup.mainloop()
    finally:
        activation.stop()
        hotkey.stop()
        tray.stop()
        guard.release()
        log.info("PortStat stopped")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
