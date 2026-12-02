"""Native Windows-styled tabular UI for PortStat."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import customtkinter as ctk

from src import __version__
from src.config import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    DOCKER_PROXY_EXES,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    ConfigManager,
    PortProcessInfo,
)
from src.killer import (
    DB_ONLY_PORTS,
    KillResult,
    dev_server_targets,
    entry_key,
    is_startup_enabled,
    restart_server,
    set_startup_enabled,
    stop_entry,
)
from src.scanner import PortScanner, filter_entries, is_port_listening

log = logging.getLogger(__name__)

DWMWA_USE_IMMERSIVE_DARK_MODE = 20

SEARCH_DEBOUNCE_MS = 200
RESIZE_SAVE_DEBOUNCE_MS = 500
QUEUE_POLL_MS = 50
RESTART_VERIFY_INTERVAL_MS = 500
RESTART_VERIFY_TIMEOUT_SEC = 20.0

HINT_WITH_HOTKEY = "Up/Down: Select  |  Del: Kill  |  Enter: Open URL  |  Ctrl+Alt+P: Toggle"
HINT_NO_HOTKEY = "Up/Down: Select  |  Del: Kill  |  Enter: Open URL  |  Ctrl+Alt+P in use by another app"

T = TypeVar("T")


class PortPopupWindow(ctk.CTk):
    """Clean, native-feeling Windows utility window for managing active TCP ports."""

    MIN_WIDTH = MIN_WINDOW_WIDTH
    MIN_HEIGHT = MIN_WINDOW_HEIGHT
    DEFAULT_WIDTH = DEFAULT_WINDOW_WIDTH
    DEFAULT_HEIGHT = DEFAULT_WINDOW_HEIGHT

    # Authentic Windows 11 neutral dark palette (no blue-slate AI tint)
    BG_WINDOW = "#191919"
    BG_TOOLBAR = "#202020"
    BG_ROW = "#191919"
    BG_ROW_ALT = "#1D1D1D"
    BG_ROW_SELECTED = "#2A2D32"
    BG_CONTROL = "#272727"
    BG_CONTROL_HOVER = "#323232"
    BORDER_HAIRLINE = "#2E2E2E"
    ACCENT_BLUE = "#0078D4"
    ACCENT_BLUE_HOVER = "#106EBE"
    DANGER_RED = "#C42B1C"
    DANGER_RED_HOVER = "#A82418"
    TEXT_PRIMARY = "#F5F5F5"
    TEXT_SECONDARY = "#A6A6A6"
    TEXT_MUTED = "#737373"

    def __init__(
        self,
        scanner: PortScanner,
        config_manager: ConfigManager,
        on_ports_changed: Callable[[], None],
        on_quit_app: Callable[[], None],
    ) -> None:
        """Initialize the main window in hidden system-tray state."""
        super().__init__()

        self._scanner = scanner
        self._config_manager = config_manager
        self._on_ports_changed = on_ports_changed
        self._on_quit_app = on_quit_app
        self._status_clear_job: str | None = None
        self._stay_open: bool = False
        self._has_positioned: bool = False

        self._all_entries: list[PortProcessInfo] = []
        self._entries: list[PortProcessInfo] = []
        self._row_frames: list[ctk.CTkFrame] = []
        self._selected_index: int = -1
        self._hint_text: str = HINT_WITH_HOTKEY
        self._search_job: str | None = None
        self._resize_job: str | None = None
        self._busy: bool = False
        self._drain_job: str | None = None
        self._verify_jobs: dict[int, str] = {}
        self._scan_in_flight: bool = False
        self._scan_pending: bool = False
        self._has_scanned: bool = False
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("PortStat")
        self.configure(fg_color=self.BG_WINDOW)
        self.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)
        self.protocol("WM_DELETE_WINDOW", self.hide_popup)

        self._build_layout()
        self._bind_shortcuts()
        self._apply_dark_title_bar()

        self.bind("<Configure>", self._on_window_configure)
        self.withdraw()
        self._drain_job = self.after(QUEUE_POLL_MS, self._drain_ui_queue)

    def destroy(self) -> None:
        """Cancel PortStat's pending timers before tearing down the window."""
        jobs = [self._drain_job, self._search_job, self._resize_job, self._status_clear_job]
        jobs.extend(self._verify_jobs.values())
        self._verify_jobs.clear()
        for job in jobs:
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
        self._drain_job = self._search_job = self._resize_job = self._status_clear_job = None
        super().destroy()

    def report_callback_exception(  # type: ignore[override]
        self, exc: type[BaseException], val: BaseException, tb: object
    ) -> None:
        """Log errors raised inside Tk callbacks (stderr is invisible under pythonw)."""
        log.error("UI callback failed", exc_info=(exc, val, tb))  # type: ignore[arg-type]
        try:
            self._set_status(f"Unexpected error: {val}", is_error=True)
        except tk.TclError:
            pass

    # Thread-safe bridge: background threads must never call Tk directly.
    def post(self, callback: Callable[[], None]) -> None:
        """Schedule ``callback`` on the Tk thread. Safe to call from any thread."""
        self._ui_queue.put(callback)

    def _drain_ui_queue(self) -> None:
        """Run callbacks queued by background threads, then re-arm the poll."""
        try:
            while True:
                callback = self._ui_queue.get_nowait()
                try:
                    callback()
                except tk.TclError:
                    return  # window destroyed during shutdown
        except queue.Empty:
            pass
        if self._drain_job is None:
            return  # destroyed while draining
        try:
            self._drain_job = self.after(QUEUE_POLL_MS, self._drain_ui_queue)
        except tk.TclError:
            self._drain_job = None

    def _run_in_background(
        self,
        work: Callable[[], T],
        on_done: Callable[[T], None],
        busy_message: str,
    ) -> None:
        """Run blocking ``work`` off the Tk thread and deliver its result via ``post``."""
        if self._busy:
            self._set_status("Still working on the previous action...", is_error=True)
            return
        self._busy = True
        self._set_status(busy_message, sticky=True)

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - surface any failure in the UI
                log.exception("background action failed: %s", busy_message)
                error = f"Action failed: {exc}"

                def fail() -> None:
                    self._busy = False
                    self._set_status(error, is_error=True)

                self.post(fail)
                return

            def finish() -> None:
                self._busy = False
                on_done(result)

            self.post(finish)

        threading.Thread(target=runner, name="PortStatAction", daemon=True).start()

    def set_hotkey_available(self, available: bool) -> None:
        """Update the status-bar hint depending on whether Ctrl+Alt+P registered."""
        self._hint_text = HINT_WITH_HOTKEY if available else HINT_NO_HOTKEY
        if self._status_clear_job is None:
            self._status_label.configure(text=self._hint_text, text_color=self.TEXT_MUTED)

    def _apply_dark_title_bar(self) -> None:
        """Apply native Windows 10/11 dark title bar via DWM."""
        if sys.platform != "win32":
            return
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id()) or self.winfo_id()
            dark_mode = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(dark_mode),
                ctypes.sizeof(dark_mode),
            )
        except Exception:
            log.debug("dark title bar unavailable", exc_info=True)

    def _bind_shortcuts(self) -> None:
        """Bind intuitive desktop keyboard shortcuts."""
        self.bind("<Escape>", lambda _e: self.hide_popup())
        self.bind("<F5>", lambda _e: self.refresh_ports())
        self.bind("<Control-f>", self._focus_search)
        self.bind("<Up>", lambda _e: self._move_selection(-1))
        self.bind("<Down>", lambda _e: self._move_selection(1))
        self.bind("<Delete>", lambda _e: self._kill_selected())
        self.bind("<Return>", self._on_enter_pressed)

    def _focus_search(self, _event: object = None) -> str:
        """Focus the search input and highlight existing text."""
        self._search_entry.focus_set()
        self._search_entry.select_range(0, "end")
        return "break"

    def _on_window_configure(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        """Save user-resized window dimensions once resizing settles."""
        if event.widget is not self or self.state() == "withdrawn":
            return
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(RESIZE_SAVE_DEBOUNCE_MS, self._save_window_size)

    def _save_window_size(self) -> None:
        """Persist the window size in logical pixels.

        ``winfo_width`` reports physical pixels, while CustomTkinter multiplies
        sizes passed to ``geometry()`` by the DPI scale. Saving physical pixels
        made the window grow by the scale factor on every launch.
        """
        self._resize_job = None
        if self.state() == "withdrawn":
            return
        scale = self._get_window_scaling() or 1.0
        new_w = max(self.MIN_WIDTH, round(self.winfo_width() / scale))
        new_h = max(self.MIN_HEIGHT, round(self.winfo_height() / scale))
        cfg = self._config_manager.config
        if new_w != cfg.window_width or new_h != cfg.window_height:
            cfg.window_width = new_w
            cfg.window_height = new_h
            self._config_manager.save()

    def _build_layout(self) -> None:
        """Construct clean native-style toolbar, column headers, table list, and status bar."""
        # Top Command Bar
        toolbar = ctk.CTkFrame(
            self,
            fg_color=self.BG_TOOLBAR,
            corner_radius=0,
            height=46,
        )
        toolbar.pack(fill="x")

        # No textvariable: CustomTkinter hides the placeholder when one is set.
        self._search_entry = ctk.CTkEntry(
            toolbar,
            placeholder_text="Filter port, process, or folder (Ctrl+F)...",
            height=30,
            corner_radius=4,
            fg_color=self.BG_WINDOW,
            border_width=1,
            border_color=self.BORDER_HAIRLINE,
            text_color=self.TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self._search_entry.pack(side="left", fill="x", expand=True, padx=(12, 8), pady=8)
        self._search_entry.bind("<KeyRelease>", self._on_search_key)

        # Scope Switch (Dev vs All)
        self._scope_var = ctk.StringVar(
            value="Dev" if self._config_manager.config.dev_ports_only else "All"
        )
        scope_btn = ctk.CTkSegmentedButton(
            toolbar,
            values=["Dev", "All"],
            variable=self._scope_var,
            width=92,
            height=30,
            corner_radius=4,
            fg_color=self.BG_WINDOW,
            selected_color=self.ACCENT_BLUE,
            selected_hover_color=self.ACCENT_BLUE_HOVER,
            unselected_color=self.BG_WINDOW,
            unselected_hover_color=self.BG_CONTROL,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._on_scope_changed,
        )
        scope_btn.pack(side="left", padx=(0, 6), pady=8)

        refresh_btn = ctk.CTkButton(
            toolbar,
            text="Refresh",
            width=62,
            height=30,
            corner_radius=4,
            fg_color=self.BG_CONTROL,
            hover_color=self.BG_CONTROL_HOVER,
            text_color=self.TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self.refresh_ports,
        )
        refresh_btn.pack(side="left", padx=(0, 6), pady=8)

        # Overflow / Tools Menu Button (keeps toolbar uncluttered)
        self._tools_btn = ctk.CTkButton(
            toolbar,
            text="Tools ▾",
            width=66,
            height=30,
            corner_radius=4,
            fg_color=self.BG_CONTROL,
            hover_color=self.BG_CONTROL_HOVER,
            text_color=self.TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._open_tools_menu,
        )
        self._tools_btn.pack(side="left", padx=(0, 12), pady=8)

        # Hairline Divider
        ctk.CTkFrame(self, height=1, fg_color=self.BORDER_HAIRLINE, corner_radius=0).pack(
            fill="x"
        )

        # Table Column Header Strip
        col_header = ctk.CTkFrame(
            self,
            fg_color=self.BG_TOOLBAR,
            corner_radius=0,
            height=26,
        )
        col_header.pack(fill="x")

        ctk.CTkLabel(
            col_header,
            text="PORT",
            width=68,
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=self.TEXT_MUTED,
        ).pack(side="left", padx=(14, 4), pady=3)

        ctk.CTkLabel(
            col_header,
            text="PROCESS / COMMAND",
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=self.TEXT_MUTED,
        ).pack(side="left", fill="x", expand=True, padx=4, pady=3)

        ctk.CTkLabel(
            col_header,
            text="ACTIONS",
            width=168,
            anchor="e",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=self.TEXT_MUTED,
        ).pack(side="right", padx=(4, 24), pady=3)

        ctk.CTkFrame(self, height=1, fg_color=self.BORDER_HAIRLINE, corner_radius=0).pack(
            fill="x"
        )

        # Scrollable Table Body
        self._scroll_frame = ctk.CTkScrollableFrame(
            self,
            fg_color=self.BG_WINDOW,
            corner_radius=0,
        )
        self._scroll_frame.pack(fill="both", expand=True)

        # Bottom Status Bar
        ctk.CTkFrame(self, height=1, fg_color=self.BORDER_HAIRLINE, corner_radius=0).pack(
            fill="x"
        )
        status_bar = ctk.CTkFrame(
            self,
            fg_color=self.BG_TOOLBAR,
            corner_radius=0,
            height=28,
        )
        status_bar.pack(fill="x")

        self._summary_label = ctk.CTkLabel(
            status_bar,
            text="0 ports",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=self.TEXT_SECONDARY,
        )
        self._summary_label.pack(side="right", padx=(8, 12), pady=3)

        self._status_label = ctk.CTkLabel(
            status_bar,
            text=self._hint_text,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=self.TEXT_MUTED,
            anchor="w",
        )
        self._status_label.pack(side="left", fill="x", expand=True, padx=(12, 4), pady=3)

        self._show_placeholder("Scanning ports...")

    def _show_placeholder(self, text: str) -> None:
        """Replace the table body with a single centered message."""
        for widget in self._scroll_frame.winfo_children():
            widget.destroy()
        ctk.CTkLabel(
            self._scroll_frame,
            text=text,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=self.TEXT_MUTED,
        ).pack(pady=48)

    def _open_tools_menu(self) -> None:
        """Display native Windows popup menu for secondary utilities and settings."""
        menu = tk.Menu(
            self,
            tearoff=0,
            bg="#252526",
            fg="#F5F5F5",
            activebackground=self.ACCENT_BLUE,
            activeforeground="#FFFFFF",
            relief="flat",
            font=("Segoe UI", 9),
        )
        menu.add_command(
            label="Find & Copy Free Port",
            command=self._handle_find_free_port,
        )
        menu.add_command(
            label="Watch Custom Port...",
            command=self._prompt_custom_pin,
        )
        menu.add_separator()
        menu.add_command(
            label="Stop All Dev Servers",
            command=self._handle_kill_all_dev,
        )
        menu.add_separator()

        pin_var = tk.BooleanVar(value=self._stay_open)
        menu.add_checkbutton(
            label="Keep Window Always on Top",
            variable=pin_var,
            command=self._toggle_stay_open,
        )

        startup_var = tk.BooleanVar(value=is_startup_enabled())
        menu.add_checkbutton(
            label="Launch on Windows Login",
            variable=startup_var,
            command=lambda: self._toggle_startup(startup_var.get()),
        )

        menu.add_separator()
        menu.add_command(label=f"PortStat v{__version__}", state="disabled")
        menu.add_command(label="Exit PortStat", command=self._on_quit_app)

        btn_x = self._tools_btn.winfo_rootx()
        btn_y = self._tools_btn.winfo_rooty() + self._tools_btn.winfo_height() + 2
        menu.tk_popup(btn_x, btn_y)

    def _prompt_custom_pin(self) -> None:
        """Open a clean native dialog to watch/pin a specific port number."""
        dialog = ctk.CTkInputDialog(
            text="Enter TCP port number to watch (1–65535):",
            title="Watch Port",
        )
        raw = dialog.get_input()
        if raw is None:
            return
        raw = raw.strip()
        if not raw.isdigit() or not (1 <= int(raw) <= 65535):
            self._set_status("Invalid port number (must be 1–65535)", is_error=True)
            return
        port = int(raw)
        if port not in self._config_manager.config.pinned_ports:
            self._config_manager.toggle_pin(port)
        self._set_status(f"Watching port :{port}")
        self.refresh_ports()
        self._on_ports_changed()

    def _apply_initial_geometry(self) -> None:
        """Position near bottom-right on first open, preserving user size/position thereafter."""
        if self._has_positioned:
            return
        self.update_idletasks()

        # Sizes are logical pixels (CustomTkinter scales them by DPI);
        # screen size and x/y offsets are physical pixels.
        scale = self._get_window_scaling() or 1.0
        left, top, right, bottom = self._get_work_area()
        margin = round(16 * scale)
        title_bar = round(40 * scale)
        max_w = max(self.MIN_WIDTH, int((right - left - 2 * margin) / scale))
        max_h = max(self.MIN_HEIGHT, int((bottom - top - 2 * margin - title_bar) / scale))
        win_w = min(max(self.MIN_WIDTH, self._config_manager.config.window_width), max_w)
        win_h = min(max(self.MIN_HEIGHT, self._config_manager.config.window_height), max_h)

        x_pos = max(left, right - round(win_w * scale) - margin)
        y_pos = max(top, bottom - round(win_h * scale) - margin - title_bar)
        self.geometry(f"{win_w}x{win_h}+{x_pos}+{y_pos}")
        self._has_positioned = True

    def _get_work_area(self) -> tuple[int, int, int, int]:
        """Return the primary monitor work area (excluding taskbar) in physical pixels.

        Tk's ``winfo_screenwidth`` is cached before CustomTkinter enables DPI
        awareness, so on scaled displays it reports logical pixels while window
        coordinates are physical. Ask Windows directly instead.
        """
        if sys.platform == "win32":
            rect = ctypes.wintypes.RECT()
            spi_getworkarea = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(
                spi_getworkarea, 0, ctypes.byref(rect), 0
            ):
                return rect.left, rect.top, rect.right, rect.bottom
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def show_popup(self) -> None:
        """Refresh port data and show the window."""
        self.refresh_ports()
        self._apply_initial_geometry()
        self.deiconify()
        self._apply_dark_title_bar()
        self.attributes("-topmost", self._stay_open)
        self.lift()
        self.focus_force()
        self._search_entry.focus_set()

    def hide_popup(self) -> None:
        """Hide window to the system tray."""
        self.withdraw()

    def toggle_popup(self) -> None:
        """Toggle window visibility."""
        if self.state() == "withdrawn":
            self.show_popup()
        else:
            self.hide_popup()

    def _toggle_stay_open(self) -> None:
        """Toggle always-on-top window behavior."""
        self._stay_open = not self._stay_open
        self.attributes("-topmost", self._stay_open)
        self._set_status(
            "Always-on-top enabled" if self._stay_open else "Always-on-top disabled"
        )

    def _toggle_startup(self, enable: bool) -> None:
        """Enable or disable Windows login autostart (PowerShell runs off the Tk thread)."""

        def on_done(active: bool) -> None:
            if active == enable:
                self._set_status(
                    "Enabled launch on Windows login"
                    if active
                    else "Disabled launch on Windows login"
                )
            else:
                self._set_status(
                    "Could not change launch on Windows login (see portstat.log)",
                    is_error=True,
                )

        self._run_in_background(
            lambda: set_startup_enabled(enable),
            on_done,
            "Updating launch on Windows login...",
        )

    def _on_scope_changed(self, value: str) -> None:
        """Switch between Dev and All ports."""
        self._config_manager.config.dev_ports_only = value == "Dev"
        self._config_manager.save()
        self.refresh_ports()

    def _set_status(
        self, message: str, is_error: bool = False, sticky: bool = False
    ) -> None:
        """Show status feedback in the bottom bar.

        Args:
            message: Text to display.
            is_error: Render in the error color.
            sticky: Keep the message until the next status update (for
                in-progress actions) instead of reverting to the hint after 3.5 s.
        """
        if self._status_clear_job is not None:
            self.after_cancel(self._status_clear_job)
            self._status_clear_job = None

        self._status_label.configure(
            text=message,
            text_color="#F28B82" if is_error else ("#A6A6A6" if sticky else "#81C995"),
        )
        if not sticky:
            self._status_clear_job = self.after(3500, self._restore_hint)

    def _restore_hint(self) -> None:
        self._status_clear_job = None
        self._status_label.configure(text=self._hint_text, text_color=self.TEXT_MUTED)

    def _copy_to_clipboard(self, value: str, label: str) -> None:
        """Copy value to clipboard and update status bar."""
        self.clipboard_clear()
        self.clipboard_append(value)
        self.update()
        self._set_status(f"Copied {label}: {value}")

    def _handle_find_free_port(self) -> None:
        """Find next open port instantaneously and copy it to clipboard."""
        free_port = self._scanner.find_free_port(preferred_start=3000)
        self._copy_to_clipboard(str(free_port), "available port")

    def _after_action(self, result: KillResult) -> None:
        """Report an action result and refresh list + tray badge."""
        self._set_status(result.message, is_error=not result.success)
        self._scanner.invalidate_docker_cache()
        self.refresh_ports()
        self._on_ports_changed()

    def _handle_kill(self, entry: PortProcessInfo) -> None:
        """Stop the server (or Docker container) behind a row without blocking the UI."""
        label = entry.docker_container or f"PID {entry.pid}"
        self._run_in_background(
            lambda: stop_entry(entry),
            self._after_action,
            f"Stopping {label} on :{entry.port}...",
        )

    def _handle_restart(self, entry: PortProcessInfo) -> None:
        """Restart a server as originally launched, then confirm the port returns."""

        def on_done(result: KillResult) -> None:
            self._after_action(result)
            if result.success and result.process is not None:
                self._set_status(result.message, sticky=True)
                self._cancel_verify(entry.port)
                self._verify_restart(
                    entry.port, result.process, time.monotonic() + RESTART_VERIFY_TIMEOUT_SEC
                )

        self._run_in_background(
            lambda: restart_server(entry.pid, entry.raw_cmdline, entry.cwd),
            on_done,
            f"Restarting :{entry.port}...",
        )

    def _verify_restart(
        self, port: int, process: subprocess.Popen[bytes], deadline: float
    ) -> None:
        """Poll until the relaunched server listens on ``port``, exits, or times out."""
        self._verify_jobs.pop(port, None)
        exit_code = process.poll()
        if exit_code is not None:
            self._set_status(
                f"Restarted server exited immediately (code {exit_code}). "
                "Check its console window.",
                is_error=True,
            )
            self.refresh_ports()
            self._on_ports_changed()
            return
        if is_port_listening(port):
            self._set_status(f"Restarted :{port} (PID {process.pid})")
            self.refresh_ports()
            self._on_ports_changed()
            return
        if time.monotonic() >= deadline:
            self._set_status(
                f"Relaunched PID {process.pid}, but :{port} is not listening yet.",
                is_error=True,
            )
            return
        self._verify_jobs[port] = self.after(
            RESTART_VERIFY_INTERVAL_MS,
            lambda: self._verify_restart(port, process, deadline),
        )

    def _cancel_verify(self, port: int) -> None:
        """Stop an earlier restart check for ``port`` (a newer restart replaces it)."""
        job = self._verify_jobs.pop(port, None)
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass

    def _handle_kill_all_dev(self) -> None:
        """Confirm, then stop all non-database dev servers in the background.

        The confirmation lists what the last scan showed. The worker rescans and
        stops only servers that were confirmed and are still running, so nothing
        the user did not see is stopped and a reused PID is never targeted.
        """
        if self._busy:
            self._set_status("Still working on the previous action...", is_error=True)
            return
        if not self._has_scanned:
            self._set_status("Still scanning ports, try again in a moment", is_error=True)
            return
        targets = dev_server_targets(self._all_entries)
        if not targets:
            self._set_status("No active dev servers running")
            return

        ports = ", ".join(f":{entry.port}" for entry in targets[:8])
        if len(targets) > 8:
            ports += f" and {len(targets) - 8} more"
        noun = "server" if len(targets) == 1 else "servers"
        if not messagebox.askyesno(
            "Stop All Dev Servers",
            f"Stop {len(targets)} dev {noun} ({ports})?\n\n"
            "Database ports are skipped. Docker containers are stopped with docker stop.",
            icon=messagebox.WARNING,
            default=messagebox.NO,
            parent=self,
        ):
            return

        # Name guards against a PID reused by a different program since the scan.
        confirmed = {(entry_key(entry), entry.name.lower()) for entry in targets}

        def work() -> KillResult:
            fresh = self._scanner.scan(search_query="", dev_only_override=True)
            still_running = [
                entry
                for entry in dev_server_targets(fresh)
                if (entry_key(entry), entry.name.lower()) in confirmed
            ]
            stopped = 0
            failures: list[str] = []
            for entry in still_running:
                result = stop_entry(entry)
                if result.success:
                    stopped += 1
                else:
                    failures.append(f":{entry.port}")
            if not still_running:
                return KillResult(True, "Those dev servers had already stopped")
            message = f"Stopped {stopped} dev server(s)"
            if failures:
                message += f"; could not stop {', '.join(failures)}"
            return KillResult(not failures, message)

        self._run_in_background(work, self._after_action, "Stopping dev servers...")

    def _handle_pin(self, port: int) -> None:
        """Toggle watch/pin status for a port."""
        pinned = self._config_manager.toggle_pin(port)
        self._set_status(f"Pinned port :{port}" if pinned else f"Unpinned port :{port}")
        self.refresh_ports()
        self._on_ports_changed()

    def _handle_open_browser(self, port: int) -> None:
        """Launch http://localhost:<port> in default browser."""
        url = f"http://localhost:{port}"
        webbrowser.open(url)
        self._set_status(f"Opened {url}")

    def _handle_open_folder(self, folder_path: str) -> None:
        """Open process working directory in File Explorer."""
        if folder_path and os.path.isdir(folder_path):
            subprocess.Popen(["explorer", folder_path])
            self._set_status(f"Opened {folder_path}")

    # Keyboard Selection Helpers
    def _select_row(self, index: int) -> None:
        """Highlight the row at ``index`` for keyboard actions."""
        if not self._row_frames:
            self._selected_index = -1
            return

        index = max(0, min(index, len(self._row_frames) - 1))
        previous = self._selected_index
        for idx in {previous, index}:
            if 0 <= idx < len(self._row_frames):
                default_bg = self.BG_ROW if idx % 2 == 0 else self.BG_ROW_ALT
                self._row_frames[idx].configure(
                    fg_color=self.BG_ROW_SELECTED if idx == index else default_bg
                )
        self._selected_index = index
        self._scroll_row_into_view(self._row_frames[index])

    def _scroll_row_into_view(self, row: ctk.CTkFrame) -> None:
        """Scroll the table so ``row`` is fully visible after keyboard navigation."""
        try:
            canvas = self._scroll_frame._parent_canvas  # type: ignore[attr-defined]
            self._scroll_frame.update_idletasks()
            content_h = self._scroll_frame.winfo_height()
            view_h = canvas.winfo_height()
            if content_h <= view_h or content_h <= 0:
                return
            row_top = row.winfo_y()
            row_bottom = row_top + row.winfo_height()
            view_top = canvas.canvasy(0)
            view_bottom = view_top + view_h
            if row_top < view_top:
                canvas.yview_moveto(row_top / content_h)
            elif row_bottom > view_bottom:
                canvas.yview_moveto((row_bottom - view_h) / content_h)
        except (tk.TclError, AttributeError):
            pass

    def _move_selection(self, delta: int) -> str:
        """Move active row selection up or down with arrow keys."""
        if not self._entries:
            return "break"
        next_idx = 0 if self._selected_index < 0 else self._selected_index + delta
        self._select_row(next_idx)
        return "break"

    def _kill_selected(self) -> None:
        """Kill the currently highlighted row when pressing Delete."""
        if self.focus_get() is self._search_entry._entry:  # type: ignore[attr-defined]
            return
        if not 0 <= self._selected_index < len(self._entries):
            return
        entry = self._entries[self._selected_index]
        label = (
            f"Docker container {entry.docker_container}"
            if entry.docker_container
            else f"{entry.name} (PID {entry.pid})"
        )
        if messagebox.askyesno(
            "Stop server",
            f"Stop {label} on :{entry.port}?",
            icon=messagebox.WARNING,
            parent=self,
        ):
            self._handle_kill(entry)

    def _on_enter_pressed(self, _event: object) -> None:
        """Open localhost URL for the highlighted row when pressing Enter."""
        if 0 <= self._selected_index < len(self._entries):
            entry = self._entries[self._selected_index]
            if entry.port not in DB_ONLY_PORTS:
                self._handle_open_browser(entry.port)

    def _on_search_key(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        """Debounce typing so the list is re-filtered once the user pauses."""
        if event.keysym in {"Up", "Down", "Return", "Escape", "Delete"}:
            return
        if self._search_job is not None:
            self.after_cancel(self._search_job)
        self._search_job = self.after(SEARCH_DEBOUNCE_MS, self._apply_filter)

    def refresh_ports(self) -> None:
        """Rescan listening sockets on a worker thread, then re-render.

        Scanning can take over a second (``docker ps``), so it never runs on the
        Tk thread. Requests made while a scan is running are merged into one
        follow-up scan, so the list always reflects the latest settings.
        """
        if self._scan_in_flight:
            self._scan_pending = True
            return
        self._scan_in_flight = True
        self._scan_pending = False

        def runner() -> None:
            try:
                entries: list[PortProcessInfo] | None = self._scanner.scan()
            except Exception:  # noqa: BLE001 - reported in the UI and the log
                log.exception("scan failed")
                entries = None
            self.post(lambda: self._on_scan_done(entries))

        threading.Thread(target=runner, name="PortStatScan", daemon=True).start()

    def _on_scan_done(self, entries: list[PortProcessInfo] | None) -> None:
        """Apply a finished scan on the Tk thread (or start the follow-up scan)."""
        self._scan_in_flight = False
        if self._scan_pending:
            self.refresh_ports()
            return
        if entries is None:
            self._set_status("Scan failed (see portstat.log)", is_error=True)
            return
        self._has_scanned = True
        self._all_entries = entries
        self._apply_filter()

    def _apply_filter(self) -> None:
        """Filter the cached scan in memory and rebuild the table rows."""
        self._search_job = None
        if not self._has_scanned:
            return  # keep the "Scanning ports..." placeholder
        previous = (
            self._entries[self._selected_index]
            if 0 <= self._selected_index < len(self._entries)
            else None
        )
        for widget in self._scroll_frame.winfo_children():
            widget.destroy()

        self._entries = filter_entries(self._all_entries, self._search_entry.get())
        self._row_frames = []
        self._selected_index = -1

        # Count distinct ports (one port can have IPv4/IPv6 or Docker + WSL rows),
        # matching the tray badge; memory counts each process once.
        port_count = len({e.port for e in self._entries})
        total_mem = round(sum({e.pid: e.memory_mb for e in self._entries}.values()), 1)
        noun = "port" if port_count == 1 else "ports"
        self._summary_label.configure(text=f"{port_count} {noun}  |  {total_mem} MB")

        if not self._entries:
            self._show_placeholder(
                "No active developer ports. Switch to 'All' to view system ports."
                if self._config_manager.config.dev_ports_only
                else "No matching listening TCP ports."
            )
            return

        for idx, entry in enumerate(self._entries):
            self._render_row(idx, entry)

        keep = 0
        if previous is not None:
            keep = next(
                (
                    idx
                    for idx, entry in enumerate(self._entries)
                    if (entry.port, entry.pid) == (previous.port, previous.pid)
                ),
                0,
            )
        self._select_row(keep)

    def _render_row(self, index: int, entry: PortProcessInfo) -> None:
        """Render a clean, flat, single-line-first Windows utility row."""
        row_bg = self.BG_ROW if index % 2 == 0 else self.BG_ROW_ALT
        row = ctk.CTkFrame(
            self._scroll_frame,
            fg_color=row_bg,
            corner_radius=0,
        )
        row.pack(fill="x")
        row.bind("<Button-1>", lambda _e, i=index: self._select_row(i))

        self._row_frames.append(row)

        # Hairline separator below each row
        ctk.CTkFrame(
            self._scroll_frame,
            height=1,
            fg_color=self.BORDER_HAIRLINE,
            corner_radius=0,
        ).pack(fill="x")

        # 1. Right-aligned compact inline action buttons
        actions = ctk.CTkFrame(row, fg_color="transparent")
        actions.pack(side="right", padx=(6, 10), pady=8)

        kill_btn = ctk.CTkButton(
            actions,
            text="Kill",
            width=44,
            height=24,
            corner_radius=4,
            fg_color=self.DANGER_RED,
            hover_color=self.DANGER_RED_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda e=entry: self._handle_kill(e),
        )
        kill_btn.pack(side="right")

        can_restart = bool(
            entry.raw_cmdline and entry.name.lower() not in DOCKER_PROXY_EXES
        )
        if can_restart:
            restart_btn = ctk.CTkButton(
                actions,
                text="Restart",
                width=52,
                height=24,
                corner_radius=4,
                fg_color=self.BG_CONTROL,
                hover_color=self.BG_CONTROL_HOVER,
                text_color=self.TEXT_PRIMARY,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                command=lambda e=entry: self._handle_restart(e),
            )
            restart_btn.pack(side="right", padx=(0, 4))

        if entry.port not in DB_ONLY_PORTS:
            open_btn = ctk.CTkButton(
                actions,
                text="Open",
                width=44,
                height=24,
                corner_radius=4,
                fg_color=self.BG_CONTROL,
                hover_color=self.BG_CONTROL_HOVER,
                text_color=self.TEXT_PRIMARY,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                command=lambda p=entry.port: self._handle_open_browser(p),
            )
            open_btn.pack(side="right", padx=(0, 4))

        pin_btn = ctk.CTkButton(
            actions,
            text="Pinned" if entry.is_pinned else "Pin",
            width=48,
            height=24,
            corner_radius=4,
            fg_color=self.ACCENT_BLUE if entry.is_pinned else self.BG_CONTROL,
            hover_color=self.ACCENT_BLUE_HOVER if entry.is_pinned else self.BG_CONTROL_HOVER,
            text_color="#FFFFFF" if entry.is_pinned else self.TEXT_SECONDARY,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda p=entry.port: self._handle_pin(p),
        )
        pin_btn.pack(side="right", padx=(0, 4))

        # 2. Left fixed-width Port column
        # Explicit height: CTkFrame defaults to 200 and propagation is off, which
        # made every row ~200 px tall. fill="y" still stretches it to the row.
        port_col = ctk.CTkFrame(row, fg_color="transparent", width=68, height=24)
        port_col.pack(side="left", fill="y", padx=(12, 4), pady=8)
        port_col.pack_propagate(False)

        port_lbl = ctk.CTkLabel(
            port_col,
            text=f":{entry.port}",
            anchor="w",
            font=ctk.CTkFont(family="Consolas", size=13, weight="bold"),
            text_color="#4CC2FF" if entry.is_dev_port else self.TEXT_SECONDARY,
            cursor="hand2",
        )
        port_lbl.pack(fill="x")
        port_lbl.bind(
            "<Button-1>",
            lambda _e, p=entry.port: self._copy_to_clipboard(
                f"http://localhost:{p}", "URL"
            ),
        )

        # 3. Middle Process + Command + Path column
        info_col = ctk.CTkFrame(row, fg_color="transparent")
        info_col.pack(side="left", fill="both", expand=True, padx=4, pady=7)
        info_col.bind("<Button-1>", lambda _e, i=index: self._select_row(i))

        top_line = ctk.CTkFrame(info_col, fg_color="transparent")
        top_line.pack(fill="x")

        name_lbl = ctk.CTkLabel(
            top_line,
            text=entry.name,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=self.TEXT_PRIMARY,
        )
        name_lbl.pack(side="left")

        meta_lbl = ctk.CTkLabel(
            top_line,
            text=f"   PID {entry.pid}  •  {entry.memory_mb} MB  •  {entry.uptime_str}",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=self.TEXT_SECONDARY,
            cursor="hand2",
        )
        meta_lbl.pack(side="left")
        meta_lbl.bind(
            "<Button-1>",
            lambda _e, pid=entry.pid: self._copy_to_clipboard(str(pid), "PID"),
        )

        cmd_lbl = ctk.CTkLabel(
            info_col,
            text=entry.command_summary,
            anchor="w",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color="#6CCB5F" if entry.docker_container else self.TEXT_SECONDARY,
        )
        cmd_lbl.pack(fill="x", pady=(1, 0))

        if entry.cwd:
            folder_name = Path(entry.cwd).name or entry.cwd
            cwd_lbl = ctk.CTkLabel(
                info_col,
                text=f"{folder_name}  —  {entry.cwd}",
                anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=10),
                text_color=self.TEXT_MUTED,
                cursor="hand2",
            )
            cwd_lbl.pack(fill="x", pady=(1, 0))
            cwd_lbl.bind(
                "<Button-1>", lambda _e, path=entry.cwd: self._handle_open_folder(path)
            )